#!/usr/bin/env python3
"""Captions for the videos in a Screening Room media folder.

    python3 tools/captions.py listen  VIDEO [VIDEO ...]              hear the words (needs a Whisper package, see below)
    python3 tools/captions.py auto    VIDEO [VIDEO ...]              captions in the words that were heard
    python3 tools/captions.py script  VIDEO [VIDEO ...] --script F   captions in the wording of a script you have
    python3 tools/captions.py borrow  VIDEO [VIDEO ...] --from SUBS [SUBS ...]
                                                                     captions carried over from another recording
                                                                     of the same script
    python3 tools/captions.py compare VIDEO [VIDEO ...] --a TAG --b TAG   how far apart two caption tracks start
    python3 tools/captions.py checkpage FOLDER                       a page to check the captions by ear
    python3 tools/captions.py selfcheck                              the built-in checks (no audio needed)

Give the parts of one video in play order ("Talk part 1.mp4" "Talk part 2.mp4"); each part gets its own caption file.

What each one does
  listen   writes a word-by-word transcript with times to _captions/<video>.words.json next to the video. It uses the
           first of these that is installed: mlx-whisper (Apple silicon), faster-whisper, openai-whisper. This is the
           only step that needs anything beyond Python, and it is slow: plan for a few minutes per hour of video on a
           recent Mac, much longer without a GPU. The other commands read that file and take seconds.
  auto     captions straight from the transcript. Made-up text that speech-to-text tools produce (a line looping, a
           held "ooooh", "thanks for watching") is dropped and counted.
  script   you have the script: its wording replaces the transcript's wherever the two agree closely, with the
           speaker's name where the speaker changes. Stretches that are not in the script keep the transcript's words;
           script lines that were not spoken are left out.
  borrow   another recording of the same script already has a caption file: its wording and cue breaks are fitted to
           this recording's own timing. Only the times change.
  compare  pairs the cues of two caption tracks of the same video by their words and reports how far apart they start.

Caption files are written next to the video as "<video>.<tag>.vtt" (tag "en" unless --tag says otherwise; auto uses
"Auto captions"), which Screening Room picks up as a subtitle track. A caption file that this tool did not write is
never replaced unless you pass --force. Each run writes a report with its numbers to _captions/ and a line to
logs/captions.log. Screening Room skips folders whose names start with "_", so _captions/ never shows on the site.

Cue rules: at most 2 lines of about 42 characters, 1 to 6 seconds, breaks at sentence and phrase ends and at pauses,
no overlaps, and a cue never starts before its first word.

Script file format (plain text, UTF-8):
    A NAME IN CAPITALS ending with a full stop or a colon, alone on a line, starts that speaker's speech.
    NAME: or NAME. followed by words on the same line works too.
    A blank line ends the speech.
    [Text in square brackets] and (text in round brackets) is a stage direction.
Stage directions are left out unless you pass --directions spoken (for readings where a narrator reads them aloud).
A Project Gutenberg file can be used as it is: its licence header and footer are skipped.
"""
from __future__ import annotations

import argparse
import bisect
import difflib
import html
import json
import logging
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
WORK = "_captions"
MADE_BY = "NOTE made by Screening Room tools/captions.py"

MAX_CHARS, MAX_LINES, MIN_DUR, MAX_DUR, PAUSE, GAP = 42, 2, 1.0, 6.0, 0.7, 0.04
NOTE = '\u266a'
SQUEEZED = []             # starts of cues dropped because they had no room at all (reported)
JOINED = []               # (direction, start) of cues joined to a neighbour to reach 1 s (reported)
JOIN_SHORT = True
TARGET_DUR = 1.3          # a cue's end is stretched into following silence up to this long (never past the next start)
FILLER = ('thank you for watching', 'thanks for watching', 'subtitles by', 'amara org', 'please subscribe', 'transcribed by',
          'transcription by', 'captions by', 'like and subscribe', 'see you in the next video', 'subscribe to my channel')
K_SMALL = 4               # alignment: differences of up to 4 words are transcription noise, longer ones are real departures
MODELS = {                # --model tag -> name for each listening package
    'turbo': {'mlx': 'mlx-community/whisper-large-v3-turbo', 'faster': 'large-v3-turbo', 'openai': 'turbo'},
    'large-v3': {'mlx': 'mlx-community/whisper-large-v3-mlx', 'faster': 'large-v3', 'openai': 'large-v3'},
    'small': {'mlx': 'mlx-community/whisper-small-mlx', 'faster': 'small', 'openai': 'small'},
    'base': {'mlx': 'mlx-community/whisper-base-mlx', 'faster': 'base', 'openai': 'base'},
}

log = logging.getLogger('captions')


def setup_log():
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    try:
        (ROOT / 'logs').mkdir(exist_ok=True)
        fh = logging.FileHandler(ROOT / 'logs' / 'captions.log', encoding='utf-8')
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter('%(asctime)s %(message)s', '%H:%M:%S'))
    log.addHandler(sh)


# ------------------------------------------------------------------ words
def norm(w):
    w = w.lower().replace('’', "'").replace('‘', "'")
    return re.sub(r"[^a-z0-9]+", '', w)


def is_vocalise(text):
    w = [norm(x) for x in text.split() if norm(x)]
    if not w or not all(re.fullmatch(r'(?:[aeiouhm]+|la+|na+|da+|doo+|ba+)', x) for x in w):
        return False
    # 'Oh!', 'I', 'Uh-huh' stay; held notes ('ooooo') and strings of syllables ('la la la') go
    return any(re.search(r'([aeiou])\1\1', x) for x in w) or len(w) >= 3


def inner_loop(words):
    """(start, k) of a k-gram repeated 4+ times in a row inside one segment, else None."""
    n = [norm(x['w']) for x in words]
    for k in range(1, 7):
        for a in range(0, len(n) - 4 * k + 1):
            g = n[a:a + k]
            if g and all(n[a + r * k:a + (r + 1) * k] == g for r in range(1, 4)):
                return a, k
    return None


def clean_transcript(d):
    """Kept words [{w, s, e, seg, end_seg}] in time order + drop counts {rule: [lines, words]}. Rules:
    no_speech  segments the listening package flagged as not speech (no_speech_prob >= 0.6)
    run        4+ consecutive identical lines: the first 2 are kept, the rest dropped
    loop       a phrase repeated 4+ times in a row inside one line: kept twice, the rest dropped
    vocalise   lines with only 'ooo', 'aaa', 'la la' and the like
    filler     the usual made-up sign-off phrases ('thanks for watching', 'subtitles by' ...)"""
    segs = [s for s in d['segments'] if (s.get('text') or '').strip()]
    drops = {'no_speech': [0, 0], 'run': [0, 0], 'loop': [0, 0], 'vocalise': [0, 0], 'filler': [0, 0]}
    keep = [True] * len(segs)
    for i, s in enumerate(segs):
        if s.get('no_speech_prob', 0) >= 0.6:
            keep[i] = False; drops['no_speech'][0] += 1; drops['no_speech'][1] += len(s.get('words') or [])
    key = lambda s: ' '.join(norm(x) for x in s['text'].split() if norm(x))
    i = 0
    while i < len(segs):
        j = i
        while j + 1 < len(segs) and key(segs[j + 1]) == key(segs[i]) and key(segs[i]):
            j += 1
        if j - i + 1 >= 4:
            for t in range(i + 2, j + 1):
                if keep[t]:
                    keep[t] = False; drops['run'][0] += 1; drops['run'][1] += len(segs[t].get('words') or [])
        i = j + 1
    words = []
    for i, s in enumerate(segs):
        if not keep[i]:
            continue
        k = key(s)
        ws = [x for x in (s.get('words') or []) if x['w'].strip()]
        if is_vocalise(s['text']):
            drops['vocalise'][0] += 1; drops['vocalise'][1] += len(ws); continue
        if any(f in k for f in FILLER):
            drops['filler'][0] += 1; drops['filler'][1] += len(ws); continue
        lp = inner_loop(ws)
        if lp:
            a, kk = lp
            r = a + 2 * kk
            while r + kk <= len(ws) and [norm(x['w']) for x in ws[r:r + kk]] == [norm(x['w']) for x in ws[a:a + kk]]:
                r += kk
            dropped = ws[a + 2 * kk:r]
            ws = ws[:a + 2 * kk] + ws[r:]
            drops['loop'][0] += 1; drops['loop'][1] += len(dropped)
        for x in ws:
            words.append({'w': x['w'].strip(), 's': float(x['s']), 'e': max(float(x['e']), float(x['s'])), 'seg': i, 'end_seg': False})
        if words and ws:
            words[-1]['end_seg'] = True
    words.sort(key=lambda x: x['s'])
    return words, drops


# ------------------------------------------------------------------ cue maker
def brk_of(word):
    w = word.rstrip('"”’\')')
    if re.search(r'[.?!…]$', w) or w.endswith('—') or w.endswith('--'):
        return 'sentence'
    if re.search(r'[,;:]$', w):
        return 'phrase'
    return None


def wrap(text, width=MAX_CHARS):
    """Up to 2 balanced lines of <= width characters, or None when it does not fit."""
    if len(text) <= width:
        return [text]
    words = text.split(' ')
    best = None
    for i in range(1, len(words)):
        a, b = ' '.join(words[:i]), ' '.join(words[i:])
        if len(a) <= width and len(b) <= width:
            score = abs(len(a) - len(b))
            if best is None or score < best[0]:
                best = (score, [a, b])
    return best[1] if best else None


def split_at_speaker(toks):
    """[tokens] -> list of runs, a new run at every token carrying a speaker name after the first."""
    runs = [[]]
    for i, t in enumerate(toks):
        if i and t.get('label'):
            runs.append([])
        runs[-1].append(t)
    return runs


def cue_lines(toks, width):
    """Lines of a cue: one speaker -> up to 2 balanced lines; two speakers (a short line joined to the next speaker's) ->
    one line each, each starting with the name; None when it does not fit."""
    runs = split_at_speaker(toks)
    if len(runs) == 1:
        return wrap(cue_text(toks), width)
    if len(runs) == 2:
        a, b = cue_text(runs[0]), cue_text(runs[1])
        return [a, b] if len(a) <= width and len(b) <= width else None
    return None


def cue_text(toks):
    t = ' '.join(x['t'] for x in toks)
    lab = toks[0].get('label')
    if lab:
        t = lab + ': ' + t
    return t


def make_cues(tokens, hard_unit_breaks=False):
    """tokens: [{t, s, e, src, sung, label?, brk?, unit?, matched?}] in time order -> cues [{s, e, lines, src, sung, toks}]."""
    cues, cur = [], []

    def close():
        if cur:
            cues.append({'toks': list(cur), 's': cur[0]['s'], 'e': cur[-1]['e'], 'src': cur[0]['src'], 'sung': cur[0]['sung']})
            cur.clear()

    for tk in tokens:
        if cur:
            last = cur[-1]
            width = MAX_CHARS - (2 if tk['sung'] else 0)
            trial = cue_text(cur + [tk])
            split = (tk['s'] - last['e'] >= PAUSE or tk['src'] != last['src'] or tk['sung'] != last['sung'] or tk.get('label')
                     or wrap(trial, width) is None or tk['e'] - cur[0]['s'] > MAX_DUR
                     or (hard_unit_breaks and tk.get('unit') != last.get('unit'))
                     or (last.get('brk') == 'sentence' and last['e'] - cur[0]['s'] >= MIN_DUR)
                     or (last.get('brk') == 'phrase' and len(cue_text(cur)) >= 50))
            if split:
                overflow = wrap(trial, width) is None and not (tk['s'] - last['e'] >= PAUSE or tk['src'] != last['src']
                                                            or tk['sung'] != last['sung'] or tk.get('label'))
                # out of room mid-sentence: break at the last sentence or phrase end inside the cue instead, and carry
                # the words after it over, so a cue does not start with the tail of the previous sentence
                j = max([i for i, x in enumerate(cur[:-1]) if x.get('brk') in ('sentence', 'phrase')] or [-1])
                if overflow and j >= 0 and len(cur) - (j + 1) <= 6 and not any(x.get('label') for x in cur[j + 1:]) \
                        and (not hard_unit_breaks or all(x.get('unit') == cur[-1].get('unit') for x in cur[j + 1:])) \
                        and wrap(cue_text(cur[j + 1:] + [tk]), width) is not None:
                    tail = cur[j + 1:]
                    del cur[j + 1:]
                    close()
                    cur.extend(tail)
                else:
                    close()
        cur.append(tk)
    close()

    # Timing: cue STARTS never move. Each cue's end is stretched into the silence after it, up to
    # TARGET_DUR (1.3 s) and never past the next cue's start; a cue that still cannot reach MIN_DUR (the next cue starts
    # within 1 s) is joined to the next cue (whose words then show < 1 s early), or else to the one before when that one
    # started at most 1 s earlier, only when the joined cue still keeps <= 2 lines,
    # the width and <= 6 s (and the same kind, no speaker change). Joins are counted (JOINED).
    def fits(x, y):
        if x['sung'] != y['sung']:
            return False
        if y['toks'][-1]['e'] - x['s'] > MAX_DUR:
            return False
        if y['toks'][0].get('label') and not x['toks'][0].get('label'):
            return False                          # a named line may only join another named line (one line each)
        return cue_lines(x['toks'] + y['toks'], MAX_CHARS - (2 if x['sung'] else 0)) is not None

    def joined(x, y):
        toks = x['toks'] + y['toks']
        nsrc = sum(1 for t in toks if t['src'] == x['src'])
        return {'toks': toks, 's': x['s'], 'e': y['e'], 'src': x['src'] if nsrc * 2 >= len(toks) else y['src'], 'sung': x['sung']}

    i = 0
    while i < len(cues):
        c = cues[i]
        nxt = cues[i + 1]['s'] if i + 1 < len(cues) else None
        if JOIN_SHORT and nxt is not None and nxt - GAP - c['s'] < MIN_DUR:
            if fits(c, cues[i + 1]):
                cues[i:i + 2] = [joined(c, cues[i + 1])]
                JOINED.append(('next', c['s'])); continue
            if i and c['s'] - cues[i - 1]['s'] <= MIN_DUR and fits(cues[i - 1], c):   # its words then show at most 1 s early
                p_ = cues[i - 1]
                cues[i - 1:i + 1] = [joined(p_, c)]
                JOINED.append(('prev', c['s'])); i -= 1; continue
        i += 1
    for i, c in enumerate(cues):
        nxt = cues[i + 1]['s'] if i + 1 < len(cues) else c['s'] + 60
        c['e'] = max(c['e'], min(c['s'] + TARGET_DUR, nxt - GAP))
        c['e'] = min(c['e'], c['s'] + MAX_DUR, nxt - GAP)
        if c['e'] <= c['s']:
            c['e'] = c['s'] + 0.2                  # no room at all: handled (dropped and counted) just below
    # last resort (rare): a cue still overlapping its neighbour has no room at all; it is dropped and counted
    keep = []
    for c in cues:
        if keep and c['s'] < keep[-1]['e'] - 1e-6:
            if keep[-1]['e'] - keep[-1]['s'] > MIN_DUR + 0.3 and c['s'] - GAP - keep[-1]['s'] >= MIN_DUR:
                keep[-1]['e'] = c['s'] - GAP
            else:
                SQUEEZED.append(c['s']); SQUEEZED_TOKS.extend(c['toks']); continue
        keep.append(c)
    cues[:] = keep
    for c in cues:
        width = MAX_CHARS - (2 if c['sung'] else 0)
        lines = cue_lines(c['toks'], width) or [cue_text(c['toks'])[:width]]
        if c['sung']:
            lines = [(NOTE + ' ' if i == 0 else '') + ln + (' ' + NOTE if i == len(lines) - 1 else '') for i, ln in enumerate(lines)]
        c['lines'] = lines
    return cues


def vtt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return '%02d:%02d:%02d.%03d' % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


SQUEEZED_TOKS = []        # the tokens of those dropped cues (for text_check)


def text_check(cues, S, st):
    """The source words that reach the cues, in cue order, must be the
    source's own word sequence with nothing repeated and nothing out of order; every source word that does not reach a cue
    must be one the alignment counted as not found, or one in a cue dropped for having no room. ok = all of that holds."""
    idx = [t['i'] for c in cues for t in c['toks'] if t.get('src') == 'script' and 'i' in t]
    dup = len(idx) - len(set(idx))
    back = sum(1 for a, b in zip(idx, idx[1:]) if b <= a)
    squeezed = len({t['i'] for t in SQUEEZED_TOKS if t.get('src') == 'script' and 'i' in t})
    missing = len(S) - len(set(idx))
    unaccounted = missing - st.get('departure_script_words', 0) - squeezed
    return {'source_words': len(S), 'source_words_in_cues': len(set(idx)), 'repeated': dup, 'out_of_order': back,
            'not_found_words': st.get('departure_script_words', 0), 'in_dropped_cues': squeezed, 'unaccounted': unaccounted,
            'ok': dup == 0 and back == 0 and unaccounted == 0}


def check_cues(cues):
    """Rule checks (for the report and the tests): lines, widths, durations, overlaps, and cue starts that are not the
    start of the cue's first word (starts never move, so this must be 0)."""
    bad = {'lines': 0, 'width': 0, 'short': 0, 'long': 0, 'overlap': 0, 'start_moved': 0}
    for i, c in enumerate(cues):
        if len(c['lines']) > MAX_LINES: bad['lines'] += 1
        if any(len(ln.replace(NOTE + ' ', '').replace(' ' + NOTE, '')) > MAX_CHARS + 2 for ln in c['lines']): bad['width'] += 1
        if c['e'] - c['s'] < MIN_DUR - 1e-6: bad['short'] += 1
        if c['e'] - c['s'] > MAX_DUR + 1e-6: bad['long'] += 1
        if i and c['s'] < cues[i - 1]['e'] - 1e-6: bad['overlap'] += 1
        if c.get('toks') and abs(c['s'] - c['toks'][0]['s']) > 1e-9: bad['start_moved'] += 1
    return bad


# ------------------------------------------------------------------ fitting wording to the words that were heard
def tokens_of(text):
    """Display words; dashes split words ('so—so—' -> 'so—', 'so—')."""
    text = re.sub(r'—(?=\S)', '— ', text)
    out = []
    for w in text.split():
        if norm(w):
            out.append(w)
        elif out:
            out[-1] += w if w in ('—', '-') else ' ' + w
    return out


def similar(sa, sb):
    """A longer difference whose letters still mostly agree (transcription mishearing, not a different line):
    both sides up to 20 words and a character match ratio of 0.55 or more."""
    if not sa or not sb or len(sa) > 20 or len(sb) > 20:
        return False
    return difflib.SequenceMatcher(None, ' '.join(sa), ' '.join(sb), autojunk=False).ratio() >= 0.55


def align(units, words, unit_regions=None, word_regions=None):
    """Align unit words (script wording) to transcript words in order. Returns (tokens for the cue maker, stats).
    Shared runs of words are the anchors (difflib, no junk heuristic); an equal run of 1 word between two
    differences is not trusted. Differences of up to K_SMALL words on each side keep the script's words with the
    transcript's timing; longer differences are real departures: the transcript's words are used there and the
    script's words in that stretch count as not found. A longer difference whose letters mostly agree (up to 20 words
    a side, character ratio >= 0.55) is treated as mishearing and also keeps the script's words. When regions are
    given (a region name per unit and per word), alignment runs region by region so it cannot drift across them."""
    S = []
    for ui, u in enumerate(units):
        tw = tokens_of(u['text'])
        for k, w in enumerate(tw):
            S.append({'t': w, 'n': norm(w), 'unit': ui, 'first': k == 0, 'last': k == len(tw) - 1, 'i': len(S)})
    keys = [None]
    regioned = unit_regions is not None and word_regions is not None
    if regioned:
        keys = [k for k in dict.fromkeys(list(unit_regions) + list(word_regions))]
    out, stats = [], {'equal_words': 0, 'small_diff_words': 0, 'departure_script_words': 0, 'fallback_words': 0, 'fallback_stretches': 0,
                      'inserted_noise_words': 0}
    for key in keys:
        # With regions, None is a real region (words before the first shared one). Each pass takes exactly its own
        # region; treating None as "everything" would align every word twice (the selfcheck guards this).
        si = [i for i in range(len(S)) if not regioned or unit_regions[S[i]['unit']] == key]
        wi = [j for j in range(len(words)) if not regioned or word_regions[j] == key]
        a = [S[i]['n'] for i in si]; b = [norm(words[j]['w']) for j in wi]
        ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
        # an 'equal' of one word squeezed between two differences is a chance match: fold it into a replace
        merged = []
        for op in ops:
            merged.append(list(op))
        changed = True
        while changed:
            changed = False
            for x in range(1, len(merged) - 1):
                t, i1, i2, j1, j2 = merged[x]
                if t == 'equal' and i2 - i1 == 1 and merged[x - 1][0] != 'equal' and merged[x + 1][0] != 'equal':
                    p, n = merged[x - 1], merged[x + 1]
                    merged[x - 1:x + 2] = [['replace', p[1], n[2], p[3], n[4]]]
                    changed = True
                    break
        for t, i1, i2, j1, j2 in merged:
            if t == 'replace' and i2 == i1:
                t = 'insert'
            if t == 'replace' and j2 == j1:
                t = 'delete'
            if t == 'equal':
                for x in range(i2 - i1):
                    s, w = S[si[i1 + x]], words[wi[j1 + x]]
                    out.append(dict(s, s=w['s'], e=w['e'], src='script', matched=True))
                stats['equal_words'] += i2 - i1
            elif t == 'replace' and ((i2 - i1) <= K_SMALL and (j2 - j1) <= K_SMALL or similar(a[i1:i2], b[j1:j2])):
                ta, tb = words[wi[j1]]['s'], words[wi[j2 - 1]]['e']
                n = i2 - i1
                for x in range(n):
                    out.append(dict(S[si[i1 + x]], s=ta + (tb - ta) * x / n, e=ta + (tb - ta) * (x + 1) / n, src='script', matched=False))
                stats['small_diff_words'] += n
            elif t == 'delete' and (i2 - i1) <= K_SMALL:
                out.append({'_interp': [S[si[i]] for i in range(i1, i2)]})
                stats['small_diff_words'] += i2 - i1
            elif t == 'insert' and (j2 - j1) <= 2:
                stats['inserted_noise_words'] += j2 - j1
            else:
                if t in ('replace', 'delete'):
                    stats['departure_script_words'] += i2 - i1
                if t in ('replace', 'insert') and j2 > j1:
                    stats['fallback_stretches'] += 1
                    for j in range(j1, j2):
                        w = words[wi[j]]
                        out.append({'t': w['w'], 's': w['s'], 'e': w['e'], 'src': 'transcript', 'unit': None, 'first': j == j1,
                                    'last': j == j2 - 1, 'matched': False, 'end_seg': w.get('end_seg')})
                    stats['fallback_words'] += j2 - j1
    # interpolate kept script words that had no transcript word (short deletions) between their neighbours
    res = []
    for i, x in enumerate(out):
        if '_interp' not in x:
            res.append(x); continue
        prev_e = res[-1]['e'] if res else None
        nxt = next((y for y in out[i + 1:] if '_interp' not in y), None)
        if prev_e is None or nxt is None:
            stats['small_diff_words'] -= len(x['_interp']); stats['departure_script_words'] += len(x['_interp']); continue
        n = len(x['_interp']); span = max(0.0, nxt['s'] - prev_e)
        for k, s in enumerate(x['_interp']):
            res.append(dict(s, s=prev_e + span * k / n, e=prev_e + span * (k + 1) / n, src='script', matched=False))
    res.sort(key=lambda x: x['s'])
    return res, S, stats


# ------------------------------------------------------------------ subtitle files
_TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _secs(m) -> float:
    h, mi, se, frac = m.group(1), m.group(2), m.group(3), m.group(4)
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(frac.ljust(3, "0")[:3]) / 1000


def _clean_sub(text: str) -> str:
    text = re.sub(r"\{[^}]*\}", "", text)
    text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    text = re.sub(r"<(?!/?(?:i|b|u)>)[^>]*>", "", text)
    return text.replace("-->", "->").strip()


def decode(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def cues_from(text: str, ext: str) -> list:
    """[(start, end, text)] from SRT, VTT or ASS/SSA text. A file that is ASS inside is read as ASS whatever its name says."""
    cues = []
    if ext not in (".ass", ".ssa") and ("[script info]" in text[:4096].lower()
                                        or re.search(r"(?im)^[ \t]*\[events\][ \t]*$", text)):
        ext = ".ass"
    if ext in (".ass", ".ssa"):
        fmt, ev = None, False
        for line in text.splitlines():
            st = line.strip()
            if st.startswith("["):
                ev = st.lower() == "[events]"
                continue
            if ev and st.lower().startswith("format:"):
                fmt = [x.strip().lower() for x in st.split(":", 1)[1].split(",")]
            elif ev and fmt and st.lower().startswith("dialogue:"):
                vals = st.split(":", 1)[1].split(",", len(fmt) - 1)
                if len(vals) != len(fmt):
                    continue
                d = dict(zip(fmt, vals))
                a, b = _TS.search(d.get("start", "")), _TS.search(d.get("end", ""))
                if a and b:
                    cues.append((_secs(a), _secs(b), _clean_sub(d.get("text", ""))))
        return sorted(c for c in cues if c[2])
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.strip("\n").split("\n")
        for i, ln in enumerate(lines):
            if "-->" in ln:
                a, b = ln.split("-->", 1)
                ma, mb = _TS.search(a), _TS.search(b)
                if ma and mb:
                    body = _clean_sub("\n".join(lines[i + 1:]))
                    if body:
                        cues.append((_secs(ma), _secs(mb), body))
                break
    return cues


def read_sub_cues(path) -> list:
    path = Path(path)
    return cues_from(decode(path.read_bytes()), path.suffix.lower())


SPEAKER_PREFIX = re.compile(r"^([A-Z][A-Z0-9 .'\u2019\-]{0,38}?(?: and [A-Z][A-Z0-9 .'\u2019\-]{0,38}?)?):\s+(?=\S)")


def units_from_subs(cues):
    """One unit per source cue line group: tags, leading dashes, music notes and [sound descriptions] are not words to
    fit; a NAME: in front of a line becomes that unit's speaker (so a carried track keeps its speaker names)."""
    units = []
    for a, b, text in cues:
        pieces, cur = [], None
        for ln in re.sub(r'<[^>]+>', '', text).split('\n'):
            ln = re.sub(r'^\s*-\s*', '', ln).replace(NOTE, ' ').replace('#', ' ')
            m = SPEAKER_PREFIX.match(ln.strip())
            spk = None
            if m:
                spk, ln = m.group(1), ln.strip()[m.end():]
            ln = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', ln)
            ln = re.sub(r'\s+', ' ', ln).strip()
            if not norm(ln):
                continue
            if spk or cur is None:
                cur = {'speaker': spk, 'text': ln, 'src_start': a}
                pieces.append(cur)
            else:
                cur['text'] += ' ' + ln
        units += pieces
    return units


# ------------------------------------------------------------------ scripts
NAME_LINE = re.compile(r"^([A-Z][A-Z0-9 .,'\u2019&\-]{0,40}?)[.:]$")
NAME_INLINE = re.compile(r"^([A-Z][A-Z0-9 .,'\u2019&\-]{1,40}?)[.:]\s+(\S.*)$")
BRACKETS = re.compile(r"\[[^\]]*\]|\([^)]*\)")


def load_script(path, directions='skip'):
    """Units [{speaker, text}] from a plain-text script (format in this file's header), or from JSON lines of
    {"sp": speaker, "t": text} (lines with other keys are ignored). directions: 'skip' or 'spoken'."""
    path = Path(path)
    raw = decode(path.read_bytes()).replace('\r\n', '\n').replace('\r', '\n')
    units = []
    if path.suffix.lower() == '.jsonl':
        for ln in raw.split('\n'):
            ln = ln.strip()
            if not ln:
                continue
            o = json.loads(ln)
            if o.get('t') and ('s' in o or 'sp' in o):
                units.append({'speaker': o.get('sp'), 'text': str(o['t'])})
        return units
    a = re.search(r"(?m)^\*\*\* ?START OF (?:THE|THIS) PROJECT GUTENBERG.*$", raw)
    b = re.search(r"(?m)^\*\*\* ?END OF (?:THE|THIS) PROJECT GUTENBERG.*$", raw)
    if a and b and a.end() < b.start():
        raw = raw[a.end():b.start()]

    def add(speaker, text):
        if directions != 'spoken':
            text = BRACKETS.sub(' ', text)
        text = re.sub(r'\s+', ' ', text).strip()
        if norm(text):
            units.append({'speaker': speaker, 'text': text})

    for para in re.split(r"\n\s*\n", raw):
        lines = [x.strip() for x in para.strip('\n').split('\n') if x.strip()]
        if not lines:
            continue
        m = NAME_LINE.match(lines[0])
        if m and len(lines) > 1 and re.search(r'[A-Z]{2}', m.group(1)):
            add(m.group(1).strip(), ' '.join(lines[1:]))
            continue
        m = NAME_INLINE.match(lines[0])
        if m and re.search(r'[A-Z]{2}', m.group(1)) and m.group(1) == m.group(1).upper():
            add(m.group(1).strip(), ' '.join([m.group(2)] + lines[1:]))
            continue
        add(None, ' '.join(lines))          # no name: narration or a direction (kept whole only with --directions spoken)
    return units


# ------------------------------------------------------------------ videos, parts, transcripts
def tool(name):
    return shutil.which(name) or shutil.which(name, path=EXTRA_BIN)


def duration_of(p: Path) -> float:
    ffprobe = tool('ffprobe')
    if not ffprobe:
        return 0.0
    r = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', str(p)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def work_dir(media: Path) -> Path:
    d = media.parent / WORK
    d.mkdir(exist_ok=True)
    return d


def words_path(media: Path) -> Path:
    return work_dir(media) / (media.name + '.words.json')


def pick_engine():
    for name, mod in (('mlx', 'mlx_whisper'), ('faster', 'faster_whisper'), ('openai', 'whisper')):
        try:
            __import__(mod)
            return name
        except Exception:
            continue
    return None


def listen_one(media: Path, model='turbo', language='en', engine=None, force=False):
    """Word-timed transcript of one file -> _captions/<file>.words.json. Settings limit made-up text: no carrying of
    earlier text into later windows, and segments flagged as not speech are dropped."""
    out = words_path(media)
    if out.exists() and not force and out.stat().st_mtime >= media.stat().st_mtime:
        log.info('listen: already have %s', out.name)
        return out
    engine = engine or pick_engine()
    if not engine:
        raise SystemExit('No listening package found. Install one of: mlx-whisper (Apple silicon), faster-whisper, openai-whisper.')
    if not tool('ffmpeg'):
        raise SystemExit('ffmpeg is needed to read the audio (brew install ffmpeg).')
    name = MODELS.get(model, {}).get(engine, model)
    lang = None if language == 'auto' else language
    dur = duration_of(media)
    log.info('listen: %s with %s %s (%.0f min of audio)', media.name, engine, name, dur / 60)
    t0 = time.time()
    segs = []
    if engine == 'mlx':
        import mlx_whisper
        r = mlx_whisper.transcribe(str(media), path_or_hf_repo=name, language=lang, word_timestamps=True,
                                   condition_on_previous_text=False, no_speech_threshold=0.6, logprob_threshold=-1.0,
                                   compression_ratio_threshold=2.4, hallucination_silence_threshold=2.0, verbose=None)
        for s in r['segments']:
            segs.append({'start': s['start'], 'end': s['end'], 'text': s['text'], 'no_speech_prob': s.get('no_speech_prob', 0),
                         'words': [{'w': w['word'], 's': w['start'], 'e': w['end'], 'p': w.get('probability', 0)} for w in s.get('words', [])]})
    elif engine == 'faster':
        from faster_whisper import WhisperModel
        m = WhisperModel(name, device='auto', compute_type='auto')
        it, _info = m.transcribe(str(media), language=lang, word_timestamps=True, condition_on_previous_text=False,
                                 no_speech_threshold=0.6, log_prob_threshold=-1.0, compression_ratio_threshold=2.4,
                                 hallucination_silence_threshold=2.0)
        for s in it:
            segs.append({'start': s.start, 'end': s.end, 'text': s.text, 'no_speech_prob': s.no_speech_prob,
                         'words': [{'w': w.word, 's': w.start, 'e': w.end, 'p': w.probability} for w in (s.words or [])]})
    else:
        import whisper
        r = whisper.load_model(name).transcribe(str(media), language=lang, word_timestamps=True, condition_on_previous_text=False,
                                                no_speech_threshold=0.6, logprob_threshold=-1.0, compression_ratio_threshold=2.4,
                                                hallucination_silence_threshold=2.0, verbose=None)
        for s in r['segments']:
            segs.append({'start': s['start'], 'end': s['end'], 'text': s['text'], 'no_speech_prob': s.get('no_speech_prob', 0),
                         'words': [{'w': w['word'], 's': w['start'], 'e': w['end'], 'p': w.get('probability', 0)} for w in s.get('words', [])]})
    wall = time.time() - t0
    keep = [s for s in segs if s['no_speech_prob'] < 0.6]
    res = {'media': media.name, 'duration_s': round(dur, 3), 'engine': engine, 'model': name, 'language': lang,
           'wall_s': round(wall, 1), 'realtime_x': round(dur / wall, 2) if wall else None,
           'segments_heard': len(segs), 'segments_kept': len(keep), 'words': sum(len(s['words']) for s in keep),
           'segments': [{'start': round(float(s['start']), 2), 'end': round(float(s['end']), 2), 'text': s['text'],
                         'no_speech_prob': round(float(s['no_speech_prob']), 3),
                         'words': [{'w': w['w'], 's': round(float(w['s']), 2), 'e': round(float(w['e']), 2), 'p': round(float(w['p']), 3)}
                                   for w in s['words']]} for s in keep]}
    tmp = out.with_name(out.name + '.tmp')
    tmp.write_text(json.dumps(res, indent=1), 'utf-8')
    os.replace(tmp, out)
    log.info('listen: %s done in %.0f s (%.1fx real time), %d words -> %s', media.name, wall, dur / max(wall, 1e-9), res['words'], out)
    return out


def load_parts(media_files):
    """Parts in play order with their words on one joined timeline: ([{file, path, duration_s, offset}], words, drops)."""
    parts, words, drops, off = [], [], {}, 0.0
    for p in media_files:
        p = Path(p)
        wp = words_path(p)
        if not wp.exists():
            raise SystemExit('No transcript for %s yet. Run: python3 tools/captions.py listen "%s"' % (p.name, p))
        d = json.loads(wp.read_text('utf-8'))
        w, dr = clean_transcript(d)
        dur = float(d.get('duration_s') or 0) or duration_of(p) or (w[-1]['e'] + 1.0 if w else 0.0)
        for x in w:
            x['s'] += off; x['e'] += off
        for k, v in dr.items():
            drops.setdefault(k, [0, 0]); drops[k][0] += v[0]; drops[k][1] += v[1]
        parts.append({'file': p.name, 'path': p, 'duration_s': dur, 'offset': off})
        words += w
        off += dur
    return parts, words, drops


def out_path(media: Path, tag: str) -> Path:
    return media.with_name(media.stem + '.' + tag + '.vtt')


def ours(path: Path) -> bool:
    try:
        return MADE_BY in path.read_text('utf-8', errors='replace')[:400]
    except OSError:
        return False


def write_parts(cues, parts, tag, kind, force=False):
    """Cues on the joined timeline -> one .vtt per part next to its video (times local to the part; a cue crossing a part
    end is cut). Written to a temporary file first, then renamed."""
    counts = {}
    for p in parts:
        dest = out_path(p['path'], tag)
        if dest.exists() and not ours(dest) and not force:
            raise SystemExit('%s exists and was not made by this tool. Pass --force to replace it, or --tag to write beside it.' % dest.name)
    for p in parts:
        a, b = p['offset'], p['offset'] + p['duration_s']
        lines = ['WEBVTT', '', '%s (%s)' % (MADE_BY, kind), '']
        n = 0
        for c in cues:
            if c['e'] <= a or c['s'] >= b:
                continue
            s, e = max(c['s'], a) - a, min(c['e'], b) - a
            if e - s < 0.2:
                continue
            lines += [vtt_time(s) + ' --> ' + vtt_time(e)] + [ln.replace('-->', '->') for ln in c['lines']] + ['']
            n += 1
        dest = out_path(p['path'], tag)
        tmp = dest.with_name(dest.name + '.tmp')
        tmp.write_text('\n'.join(lines), 'utf-8')
        os.replace(tmp, dest)
        counts[p['file']] = n
    return counts


def report_path(parts, kind, tag):
    first = parts[0]['path']
    return work_dir(first) / ('%s.%s.%s.report.json' % (first.stem, kind, re.sub(r'[^A-Za-z0-9]+', '_', tag)))


def q(v, p, nd=3):
    return round(sorted(v)[min(len(v) - 1, int(p * len(v)))], nd) if v else None


# ------------------------------------------------------------------ builders
def build_auto(media_files, tag='Auto captions', force=False):
    SQUEEZED.clear(); SQUEEZED_TOKS.clear(); JOINED.clear()
    parts, words, drops = load_parts(media_files)
    toks = []
    for w in words:
        b = brk_of(w['w']) or ('phrase' if w['end_seg'] else None)
        toks.append({'t': w['w'], 's': w['s'], 'e': w['e'], 'src': 'auto', 'sung': False, 'brk': b})
    cues = make_cues(toks)
    counts = write_parts(cues, parts, tag, 'auto', force)
    rep = {'kind': 'auto', 'tag': tag, 'parts': counts, 'cues': len(cues), 'words_kept': len(words),
           'drops': {k: {'lines': v[0], 'words': v[1]} for k, v in drops.items()}, 'rule_check': check_cues(cues),
           'squeezed_cues_dropped': len(SQUEEZED), 'joined_short_cues': len(JOINED),
           'made': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    report_path(parts, 'auto', tag).write_text(json.dumps(rep, indent=1), 'utf-8')
    log.info('auto %s: %d cues, drops %s, rule check %s', parts[0]['file'], len(cues), rep['drops'], rep['rule_check'])
    return rep


def build_fitted(media_files, units, kind, tag='en', speakers=True, hard_unit_breaks=False, extra=None, force=False):
    """Fit units (script lines or another recording's cues) to these files' words and write the caption files.
    Returns the report (also written to _captions/)."""
    SQUEEZED.clear(); SQUEEZED_TOKS.clear(); JOINED.clear()
    parts, words, drops = load_parts(media_files)
    toks, S, st = align(units, words)
    last_spk = None
    for x in toks:
        x['sung'] = False
        if x['src'] == 'script':
            x['brk'] = 'sentence' if x['last'] else brk_of(x['t'])
            spk = units[x['unit']].get('speaker')
            if x['first']:
                if spk and speakers and spk != last_spk:
                    x['label'] = spk
                last_spk = spk               # a unit without a name (narration) makes the next speaker's name show again
        else:
            x['brk'] = brk_of(x['t']) or ('phrase' if x.get('end_seg') else None)
            last_spk = None                  # speaker unknown in a stretch not in the source: name the next speaker again
    cues = make_cues(toks, hard_unit_breaks=hard_unit_breaks)
    counts = write_parts(cues, parts, tag, kind, force)
    found = sorted({x['unit'] for x in toks if x['src'] == 'script'})
    cue_time = {'script': 0.0, 'transcript': 0.0}
    for c in cues:
        cue_time[c['src']] += c['e'] - c['s']
    dist = []
    for c in cues:
        if c['src'] != 'script':
            continue
        m = [t for t in c['toks'] if t.get('matched')]
        if m:
            dist.append(abs(c['s'] - m[0]['s']))
    rep = {'kind': kind, 'tag': tag, 'parts': counts, 'units': len(units), 'units_found': len(found),
           'units_not_found': len(units) - len(found), 'source_words': len(S), 'align': st, 'cues': len(cues),
           'cues_source_wording': sum(1 for c in cues if c['src'] == 'script'),
           'cues_transcript_wording': sum(1 for c in cues if c['src'] == 'transcript'),
           'cue_seconds': {k: round(v, 1) for k, v in cue_time.items()},
           'share_of_caption_time_in_source_wording': round(cue_time['script'] / max(1e-9, sum(cue_time.values())), 3),
           'cue_start_vs_first_heard_word_s': {'n': len(dist), 'median': q(dist, .5), 'p90': q(dist, .9),
                                               'max': round(max(dist), 3) if dist else None,
                                               'within_0_5': round(sum(1 for v in dist if v <= 0.5) / max(1, len(dist)), 3)},
           'speaker_names': speakers, 'drops': {k: {'lines': v[0], 'words': v[1]} for k, v in drops.items()},
           'rule_check': check_cues(cues), 'squeezed_cues_dropped': len(SQUEEZED), 'joined_short_cues': len(JOINED),
           'made': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    rep['text_check'] = text_check(cues, S, st)
    rep['doubled_cues'] = sum(1 for c in cues if doubled([norm(t['t']) for t in c['toks'] if norm(t['t'])]))
    # spot checks spread through the video: the caption's words against the words heard at that time
    spots = []
    sc = [c for c in cues if c['src'] == 'script']
    for i in range(12):
        if not sc:
            break
        c = sc[min(len(sc) - 1, int((i + 0.5) * len(sc) / 12))]
        tw = [w for w in words if w['s'] < c['e'] + 0.3 and w['e'] > c['s'] - 0.3]
        cw = [norm(t['t']) for t in c['toks']]
        twn = [norm(w['w']) for w in tw]
        overlap = sum(1 for w in cw if w in twn) / max(1, len(cw))
        part = max((p for p in parts if p['offset'] <= c['s']), key=lambda p: p['offset'])
        spots.append({'file': part['file'], 'at_s': round(c['s'] - part['offset'], 2), 'for_s': round(c['e'] - c['s'], 2),
                      'overlap': round(overlap, 2), 'agree': overlap >= 0.5, 'caption': ' / '.join(c['lines']),
                      'heard': ' '.join(w['w'] for w in tw)})
    rep['spot_checks'] = spots
    rep['spot_checks_agree'] = sum(1 for s in spots if s['agree'])
    rep.update(extra or {})
    report_path(parts, kind, tag).write_text(json.dumps(rep, indent=1), 'utf-8')
    log.info('%s %s: %d of %d lines found, %d cues (%d source wording, %d transcript), %.1f%% of caption time in source wording, '
             'start vs first heard word median %s s, text check %s', kind, parts[0]['file'], len(found), len(units), len(cues),
             rep['cues_source_wording'], rep['cues_transcript_wording'], 100 * rep['share_of_caption_time_in_source_wording'],
             rep['cue_start_vs_first_heard_word_s']['median'], 'ok' if rep['text_check']['ok'] else 'FAILED')
    return rep


def doubled(words):
    """3+ pairs in a row of a word said twice, each pair a different word from the one before (x x y y z z). Real speech
    gives at most two such pairs in a row; a fitting bug that places every word twice gives long runs."""
    for i in range(len(words) - 5):
        run = 0; j = i
        while j + 1 < len(words) and words[j] == words[j + 1] and (run == 0 or words[j] != words[j - 2]):
            run += 1; j += 2
        if run >= 3:
            return True
    return False


# ------------------------------------------------------------------ comparing two caption tracks
def _wl(t):
    t = re.sub(r'<[^>]+>|\[[^\]]*\]', ' ', t).replace(NOTE, ' ')
    t = re.sub(r"(?m)^[A-Z][A-Z0-9 .'\u2019\-]*(?: and [A-Z][A-Z0-9 .'\u2019\-]*)?:\s", '', t)       # a speaker name in front
    return [norm(x) for x in t.split() if norm(x)]


def joined_cues(media_files, tag):
    out, off = [], 0.0
    for p in media_files:
        p = Path(p)
        f = out_path(p, tag)
        if not f.exists():
            raise SystemExit('No caption file %s' % f.name)
        out += [(a + off, b + off, t) for a, b, t in read_sub_cues(f)]
        wp = words_path(p)
        dur = float(json.loads(wp.read_text('utf-8')).get('duration_s') or 0) if wp.exists() else 0.0
        off += dur or duration_of(p)
    return sorted(out)


def compare(own, car):
    """Cue starts of track B (car) against track A (own): each A cue of 3+ words is paired with the B cue whose words
    match best (word overlap >= 0.8, starts within 30 s); differences of start times in seconds."""
    cw = [(a, set(_wl(t))) for a, b, t in car]
    starts = [c[0] for c in cw]
    diffs = []
    for a, b, t in own:
        w = _wl(t)
        if len(w) < 3:
            continue
        lo, hi = bisect.bisect_left(starts, a - 30), bisect.bisect_right(starts, a + 30)
        best = None
        for k in range(lo, hi):
            ov = sum(1 for x in w if x in cw[k][1]) / len(w)
            if ov >= 0.8 and (best is None or ov > best[0] or (ov == best[0] and abs(cw[k][0] - a) < abs(best[1] - a))):
                best = (ov, cw[k][0])
        if best:
            diffs.append(best[1] - a)
    ad = [abs(x) for x in diffs]
    n3 = sum(1 for a, b, t in own if len(_wl(t)) >= 3)
    return {'a_cues': len(own), 'a_cues_3plus_words': n3, 'b_cues': len(car), 'paired': len(diffs),
            'paired_share': round(len(diffs) / max(1, n3), 3),
            'signed_median_s': q(diffs, .5, 2), 'abs_median_s': q(ad, .5, 2), 'abs_p90_s': q(ad, .9, 2),
            'abs_max_s': round(max(ad), 2) if ad else None,
            'within_0_5_share': round(sum(1 for x in ad if x <= 0.5) / max(1, len(ad)), 3),
            'within_1_share': round(sum(1 for x in ad if x <= 1) / max(1, len(ad)), 3)}


# ------------------------------------------------------------------ check page
PAGE_CSS = """
body{font:19px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;background:#f6f4ef;color:#1d1d1f}
main{width:80%;max-width:1200px;margin:0 auto;padding:28px 0 80px}
h1{font-size:1.7rem;margin:0 0 6px} h2{font-size:1.3rem;margin:38px 0 8px} p.lead{margin:0 0 18px;color:#444}
table{border-collapse:collapse;width:100%;margin:10px 0 18px;background:#fff} th,td{text-align:left;padding:9px 12px;border-bottom:1px solid #e3e0d8;vertical-align:top}
th{font-size:.95rem;color:#555} td.n{font-variant-numeric:tabular-nums;white-space:nowrap}
.ok{color:#17663a;font-weight:600} .bad{color:#a12222;font-weight:600}
.spot{background:#fff;border:1px solid #e3e0d8;border-radius:10px;padding:12px 14px;margin:10px 0;display:grid;grid-template-columns:auto 1fr;gap:6px 16px;align-items:start}
.spot button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid #888;background:#fff;cursor:pointer;grid-row:span 2}
.spot .cap{font-weight:600} .spot .heard{color:#555} audio,video{width:100%;margin:6px 0 4px}
small{color:#666}
"""
PAGE_JS = """
function playSpot(id, at, dur){var m=document.getElementById(id);m.currentTime=Math.max(0,at-1);m.play();
 clearTimeout(m._t);m._t=setTimeout(function(){m.pause()},(dur+2.5)*1000);}
"""


def checkpage(folder):
    """One page for every report in FOLDER/_captions: the numbers, and for each fitted track 12 moments to play and compare
    by ear with the caption shown at that moment. Returns the page's path."""
    folder = Path(folder)
    wd = folder / WORK
    reps = sorted(wd.glob('*.report.json'))
    if not reps:
        raise SystemExit('No reports in %s yet.' % wd)
    out = ['<!doctype html><meta charset="utf-8"><title>Caption check</title><style>%s</style><main>' % PAGE_CSS,
           '<h1>Caption check: %s</h1>' % html.escape(folder.name),
           '<p class="lead">Numbers from each run, then moments to check by ear: press Play and read the caption while you listen. '
           'Times are measured against the words the listening step heard, not against hand-timed captions.</p>']
    rows, spots_html, n = [], [], 0
    for rp in reps:
        r = json.loads(rp.read_text('utf-8'))
        name = rp.name[:-len('.report.json')]
        if r.get('kind') == 'compare':
            rows.append('<tr><td>%s</td><td>compare</td><td class="n">%s of %s lines paired</td>'
                        '<td class="n">%s%% within 0.5 s, %s%% within 1 s<br><small>of the same line in the other track</small></td><td></td></tr>'
                        % (html.escape(name), r['paired'], r['a_cues_3plus_words'],
                           round(100 * r['within_0_5_share']), round(100 * r['within_1_share'])))
            continue
        if r.get('kind') == 'auto':
            bad = sum(v for k, v in r['rule_check'].items() if k != 'short')
            rows.append('<tr><td>%s</td><td>auto</td><td class="n">%s cues</td><td></td><td class="n %s">%s</td></tr>'
                        % (html.escape(name), r['cues'], 'ok' if not bad else 'bad', 'rules ok' if not bad else 'rule problems: %d' % bad))
            continue
        st = r['cue_start_vs_first_heard_word_s']
        bad = sum(v for k, v in r['rule_check'].items() if k != 'short') + r.get('doubled_cues', 0) + (0 if r['text_check']['ok'] else 1)
        rows.append('<tr><td>%s</td><td>%s</td><td class="n">%s of %s lines found<br>%s%% of caption time in source wording</td>'
                    '<td class="n">%s%% within 0.5 s</td><td class="n %s">%s<br>'
                    '<small>spot checks %s of %s</small></td></tr>'
                    % (html.escape(name), html.escape(r['kind']), r['units_found'], r['units'],
                       round(100 * r['share_of_caption_time_in_source_wording'], 1),
                       round(100 * st['within_0_5'], 1), 'ok' if not bad else 'bad',
                       'text and rules ok' if not bad else 'problems: %d' % bad, r['spot_checks_agree'], len(r['spot_checks'])))
        files = list(dict.fromkeys(s['file'] for s in r['spot_checks']))
        spots_html.append('<h2>%s <small>(%s)</small></h2>' % (html.escape(name), html.escape(r['kind'])))
        ids = {}
        for f in files:
            n += 1
            ids[f] = 'm%d' % n
            spots_html.append('<div><small>%s</small><audio id="m%d" controls preload="none" src="../%s"></audio></div>'
                              % (html.escape(f), n, html.escape(f).replace(' ', '%20')))
        for s in r['spot_checks']:
            mm = int(s['at_s'] // 60)
            spots_html.append('<div class="spot"><button onclick="playSpot(\'%s\',%s,%s)">Play %d:%02d</button>'
                              '<div class="cap">%s</div><div class="heard">heard: %s <small>(%s)</small></div></div>'
                              % (ids[s['file']], s['at_s'], s['for_s'], mm, int(s['at_s'] % 60), html.escape(s['caption']),
                                 html.escape(s['heard']), 'agrees' if s['agree'] else 'differs'))
    out.append('<table><tr><th>Track</th><th>Kind</th><th>Wording</th><th>Captions starting on a word that was heard</th><th>Checks</th></tr>'
               + ''.join(rows) + '</table>')
    out += spots_html
    out.append('</main><script>%s</script>' % PAGE_JS)
    page = wd / 'check.html'
    page.write_text('\n'.join(out), 'utf-8')
    log.info('check page: %s', page)
    return page


# ------------------------------------------------------------------ built-in checks
def selfcheck():
    import random
    import tempfile
    ok = fail = 0

    def check(name, got, want=True):
        nonlocal ok, fail
        if got == want:
            ok += 1
        else:
            fail += 1
            print('FAIL %s: got %r, wanted %r' % (name, got, want))

    script = """*** START OF THE PROJECT GUTENBERG EBOOK TEST ***

THE GARDEN TALK

[The shed. Morning.]

ROWAN.
Good morning, everyone. Thank you for coming out so early on a Saturday.
[Holds up a trowel.] Today we are going to talk about soil, and why it matters.

ASH.
Is it true that you should never dig when the ground is wet?

ROWAN.
Mostly true. Wet soil packs down hard, and roots cannot push through it afterwards.

ASH: Then what do we do after a week of rain?

ROWAN.
We wait, we drink tea, and we sharpen the tools until the beds have dried out again.

*** END OF THE PROJECT GUTENBERG EBOOK TEST ***
"""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sp = td / 'talk.txt'
        sp.write_text(script, 'utf-8')
        units = load_script(sp)
        check('script: speeches', [u['speaker'] for u in units], [None, 'ROWAN', 'ASH', 'ROWAN', 'ASH', 'ROWAN'])
        check('script: direction left out', 'trowel' in units[1]['text'], False)
        check('script: direction kept when spoken', 'trowel' in load_script(sp, 'spoken')[2]['text'], True)
        check('script: gutenberg header skipped', any('GUTENBERG' in u['text'] for u in units), False)
        # a fake transcript of two "recordings": every spoken word with a time, a few misheard, one ad-lib, split in two parts
        def fake(seed_shift, pace):
            t, segs, cur = 1.0, [], []
            spoken = []
            for u in units[1:]:
                spoken += u['text'].split() + ['|']
            adlib = 'and before I forget the kettle is on in the corner if anybody wants some'.split()
            spoken = spoken[:40] + adlib + ['|'] + spoken[40:]
            r2 = random.Random(7 + seed_shift)
            for w in spoken:
                if w == '|':
                    if cur:
                        segs.append(cur); cur = []
                    t += 0.9 * pace
                    continue
                d = (0.18 + 0.03 * len(w)) * pace
                heard = w if r2.random() > 0.06 else w[:-1] + 'x'
                cur.append({'w': ' ' + heard, 's': round(t, 2), 'e': round(t + d, 2), 'p': 0.9})
                t += d + 0.05
            if cur:
                segs.append(cur)
            return [{'start': s[0]['s'], 'end': s[-1]['e'], 'text': ''.join(x['w'] for x in s), 'no_speech_prob': 0.01, 'words': s} for s in segs], t

        def make(name, shift, pace):
            segs, end = fake(shift, pace)
            cut = segs[len(segs) // 2]['start'] - 0.4
            files = []
            for k, (a, b) in enumerate(((0.0, cut), (cut, end + 1.0)), 1):
                m = td / ('%s part %d.mp4' % (name, k))
                m.write_bytes(b'')
                part = []
                for s in segs:
                    if a <= s['start'] < b:
                        part.append({'start': round(s['start'] - a, 2), 'end': round(s['end'] - a, 2), 'text': s['text'], 'no_speech_prob': 0.01,
                                     'words': [dict(w, s=round(w['s'] - a, 2), e=round(w['e'] - a, 2)) for w in s['words']]})
                if k == 1:
                    part.append({'start': b - a - 0.3, 'end': b - a - 0.1, 'text': ' Thanks for watching!', 'no_speech_prob': 0.01,
                                 'words': [{'w': ' Thanks', 's': b - a - 0.3, 'e': b - a - 0.2, 'p': 0.5}]})
                words_path(m).write_text(json.dumps({'media': m.name, 'duration_s': round(b - a, 3), 'segments': part}), 'utf-8')
                files.append(m)
            return files

        A = make('Talk A', 0, 1.0)
        B = make('Talk B', 5, 1.25)
        ra = build_fitted(A, units, 'script')
        check('script fit: text check', ra['text_check']['ok'])
        check('script fit: no doubled cues', ra['doubled_cues'], 0)
        check('script fit: rules', {k: v for k, v in ra['rule_check'].items() if k != 'short'},
              {'lines': 0, 'width': 0, 'long': 0, 'overlap': 0, 'start_moved': 0})
        check('script fit: most caption time in script wording', ra['share_of_caption_time_in_source_wording'] > 0.6)
        check('script fit: filler dropped', ra['drops']['filler']['lines'], 1)
        a1 = out_path(A[0], 'en').read_text('utf-8')
        check('caption file: marked as ours', MADE_BY in a1)
        check('caption file: speaker name shown', 'ROWAN: Good morning' in a1)
        check('caption file: ad-lib kept in transcript words', 'kettle' in a1 + out_path(A[1], 'en').read_text('utf-8'))
        check('caption file: two parts written', out_path(A[1], 'en').exists())
        first_b = read_sub_cues(out_path(A[1], 'en'))[0][0]
        check('caption file: part 2 times start near zero', first_b < 5.0)
        # borrow A's captions for B
        src = [c for f in A for c in read_sub_cues(out_path(f, 'en'))]
        ub = units_from_subs(src)
        check('borrow: speaker names read from the source cues', any(u['speaker'] == 'ROWAN' for u in ub))
        rb = build_fitted(B, ub, 'borrowed', tag='borrowed', hard_unit_breaks=True)
        check('borrow: text check', rb['text_check']['ok'])
        check('borrow: no doubled cues', rb['doubled_cues'], 0)
        build_fitted(B, units, 'script')
        cmp_ = compare(joined_cues(B, 'en'), joined_cues(B, 'borrowed'))
        check('compare: most lines paired', cmp_['paired_share'] > 0.6)
        check('compare: borrowed starts match direct ones', cmp_['abs_median_s'] is not None and cmp_['abs_median_s'] <= 0.5)
        # a caption file someone else made is not replaced
        theirs = out_path(A[0], 'fr')
        theirs.write_text('WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nBonjour\n', 'utf-8')
        try:
            build_fitted(A, units, 'script', tag='fr')
            check('not ours: refused', False)
        except SystemExit:
            check('not ours: refused', True)
        check('not ours: untouched', 'Bonjour' in theirs.read_text('utf-8'))
        rauto = build_auto(A)
        check('auto: rules', {k: v for k, v in rauto['rule_check'].items() if k != 'short'},
              {'lines': 0, 'width': 0, 'long': 0, 'overlap': 0, 'start_moved': 0})
        page = checkpage(td)
        check('check page written', page.exists() and 'Play' in page.read_text('utf-8'))
    check('doubled detector', doubled('a a b b c c d'.split()))
    check('doubled detector: real speech', doubled('no no well well then'.split()), False)
    check('srt', read_cues_text("1\n00:00:01,500 --> 00:00:03,000\nHello\n", '.srt'), [(1.5, 3.0, 'Hello')])
    check('wrap', wrap('one two three four five six seven eight nine ten eleven twelve', 42) is not None)
    check('vocalise', is_vocalise('Ooooooh la la la'))
    check('loop', inner_loop([{'w': x} for x in 'go go go go'.split()]), (0, 1))
    print('selfcheck: %d passed, %d failed' % (ok, fail))
    return 1 if fail else 0


def read_cues_text(text, ext):
    return cues_from(text, ext)


# ------------------------------------------------------------------ command line
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Captions for Screening Room videos. See the top of this file.')
    sp = ap.add_subparsers(dest='cmd', required=True)
    a = sp.add_parser('listen'); a.add_argument('media', nargs='+')
    a.add_argument('--model', default='turbo', help='turbo (default), large-v3, small, base, or a model name your package knows')
    a.add_argument('--language', default='en', help='language code, or auto')
    a.add_argument('--engine', choices=['mlx', 'faster', 'openai']); a.add_argument('--force', action='store_true')
    a = sp.add_parser('auto'); a.add_argument('media', nargs='+'); a.add_argument('--tag', default='Auto captions'); a.add_argument('--force', action='store_true')
    a = sp.add_parser('script'); a.add_argument('media', nargs='+'); a.add_argument('--script', required=True)
    a.add_argument('--directions', choices=['skip', 'spoken'], default='skip'); a.add_argument('--no-speakers', action='store_true')
    a.add_argument('--tag', default='en'); a.add_argument('--force', action='store_true')
    a = sp.add_parser('borrow'); a.add_argument('media', nargs='+'); a.add_argument('--from', dest='src', nargs='+', required=True)
    a.add_argument('--no-speakers', action='store_true'); a.add_argument('--tag', default='en'); a.add_argument('--force', action='store_true')
    a = sp.add_parser('compare'); a.add_argument('media', nargs='+'); a.add_argument('--a', required=True); a.add_argument('--b', required=True)
    a = sp.add_parser('checkpage'); a.add_argument('folder')
    sp.add_parser('selfcheck')
    args = ap.parse_args(argv)
    setup_log()
    if args.cmd == 'selfcheck':
        return selfcheck()
    if args.cmd == 'checkpage':
        print(checkpage(args.folder))
        return 0
    media = [Path(m).expanduser().resolve() for m in args.media]
    for m in media:
        if not m.is_file():
            raise SystemExit('Not a file: %s' % m)
    if args.cmd == 'listen':
        for m in media:
            listen_one(m, args.model, args.language, args.engine, args.force)
    elif args.cmd == 'auto':
        rep = build_auto(media, args.tag, args.force)
        print(json.dumps(rep, indent=1))
    elif args.cmd == 'script':
        units = load_script(args.script, args.directions)
        if not units:
            raise SystemExit('No lines found in %s (see the script format at the top of this file).' % args.script)
        rep = build_fitted(media, units, 'script', args.tag, speakers=not args.no_speakers, force=args.force,
                           extra={'script': Path(args.script).name, 'directions': args.directions})
        print(json.dumps({k: v for k, v in rep.items() if k != 'spot_checks'}, indent=1))
    elif args.cmd == 'borrow':
        cues = [c for f in args.src for c in read_sub_cues(Path(f).expanduser())]
        units = units_from_subs(cues)
        if not units:
            raise SystemExit('No cues with words in %s' % ', '.join(args.src))
        rep = build_fitted(media, units, 'borrowed', args.tag, speakers=not args.no_speakers, hard_unit_breaks=True, force=args.force,
                           extra={'source_files': [Path(f).name for f in args.src], 'source_cues': len(cues)})
        rep['cue_ratio_to_source'] = round(rep['cues'] / max(1, len(cues)), 3)
        report_path([{'path': media[0]}], 'borrowed', args.tag).write_text(json.dumps(rep, indent=1), 'utf-8')
        print(json.dumps({k: v for k, v in rep.items() if k != 'spot_checks'}, indent=1))
    elif args.cmd == 'compare':
        r = compare(joined_cues(media, args.a), joined_cues(media, args.b))
        r.update({'kind': 'compare', 'a': args.a, 'b': args.b, 'made': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})
        p = work_dir(media[0]) / ('%s.compare.%s_vs_%s.report.json' % (media[0].stem, re.sub(r'[^A-Za-z0-9]+', '_', args.a), re.sub(r'[^A-Za-z0-9]+', '_', args.b)))
        p.write_text(json.dumps(r, indent=1), 'utf-8')
        log.info('compare %s: %s', media[0].name, json.dumps(r))
        print(json.dumps(r, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
