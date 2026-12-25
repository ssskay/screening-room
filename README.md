# Screening Room: a private streaming site for your own videos

Have some videos you want to share with friends or family? Screening Room is a self-hosted, password-protected site for them.
Point it at a folder of your own videos (home videos, recorded talks, con panels, public-domain films) and it gives the people you invite a streaming-style site to browse and watch in the browser.
I built it to share videos with friends without uploading them anywhere.

![Home page with the demo films](docs/screenshot-home.png)

It's one Python file with no packages to install. Each folder becomes a series, each video gets a card, and friends can search, filter, pick up where they left off, and ask you for things you don't have up yet. If ffmpeg is installed, cards show stills, running times and resolutions; without it, videos get title cards and still play.

![A series page with filters](docs/screenshot-series.png)

![Watching a video, with chapter buttons under the player](docs/screenshot-video.png)

## What it's for

Videos you own and want a small group to watch:

- family home videos, for relatives who live in other cities
- kids' recitals, school plays and games that shouldn't go on a public site
- wedding footage for the guests
- a club's or group's own recordings: meetup talks, rehearsals, game nights
- your own stream archives
- recorded classes and workshops for one group of students

## Use it

### On a Mac

Double-click **Open Screening Room.command**. The first time, it makes `config.json`, an empty `media` folder, a password for your friends and an owner key. It starts the site and opens it in a new browser window, logged in as you.

Put your videos in `media/`, then double-click **Rebuild index.command**. It scans the folder, reads any `info.json` files next to the videos, and makes stills if ffmpeg is installed (`brew install ffmpeg`). The site picks up the new index by itself.

To try it before adding your own videos, use the demo films (the ones in the screenshots). `python3 tools/fetch_demo_films.py` downloads three Blender Foundation open movies (about 940 MB) from download.blender.org into `demo-films/`, and `python3 tools/make_demo_excerpts.py` cuts excerpts, a two-part video and chapters from them. Set `media_folder` to `demo-films` and `collections_file` to `collections.demo.json` in `config.json`, then rebuild the index.

Without downloading anything, `python3 tools/make_sample_library.py` draws a dozen short test-pattern videos into `sample-library/` with ffmpeg.

### Anywhere else

You need Python 3.10 or newer. ffmpeg is optional.

```
python3 screening_room.py                  # start the site
python3 screening_room.py index --stills   # rebuild the index and make stills
python3 screening_room.py owner-link       # print your owner login link
python3 screening_room.py selfcheck        # run the built-in checks
```

The site runs on http://127.0.0.1:5570/ by default. The friends' password is printed the first time and kept in `friend_password.txt`. You log in as the owner with the link from `owner-link`; that session can star videos as picks and see the Owner page, which lists requests and the friends' password.

## How to lay out the folder

```
media/
  Garden Club Talks 2024/          a folder is a series
    info.json                      optional: about the whole series
    2024-03-14 Soil Basics.mp4     a date at the start of the name becomes the video's date
    2024-03-14 Soil Basics.info.json
    2024-05-09 Seed Saving.mp4
    2024-05-09 Seed Saving.en.srt  subtitles (.srt or .vtt) with the same name
    2024-07-11 Pruning.mp4
    2024-07-11 Pruning.chapters.json
  Family Trip/
    Day 3 Tide Pools part 1.mp4    "part 1", "part 2" (or -pt1, -pt2) play as one video in parts
    Day 3 Tide Pools part 2.mp4
  Backyard Telescope Night.mp4     a video outside any folder is a standalone video
```

Folders whose names start with `.` or `_` are skipped. Subfolders inside a series folder belong to that series. A picture with the same name as a video (`2024-03-14 Soil Basics.jpg`), or a `poster.jpg` in a series folder, is used when there are no stills.

MP4 files with H.264 video and AAC audio play in every browser. HEVC, AV1 and WebM files play in browsers that support them; the site asks each browser. Anything else (MKV, AVI, MPEG, and so on) is listed with a note that the format doesn't play in browsers, and an **I'm interested** button that tells you someone wants it. Converting those files to H.264 MP4 makes them playable.

### A cloud drive or another computer

The media folder can be anywhere the computer running the site can read, including a cloud drive mounted as a folder (for example with rclone). The site only reads the files.

## Sidecar files

A video's info file sits next to it with the same name plus `.info.json` (`2024-03-14 Soil Basics.info.json`); a series' `info.json` sits in its folder. Every field is optional:

```json
{
  "title": "Soil Basics",
  "date": "2024-03-14",
  "place": "Community garden shed",
  "people": [{"name": "Tobias Fennimore", "role": "Speaker"}],
  "tags": ["gardening", "soil"],
  "notes": "How to read your soil before spring planting.",
  "poster": "soil-basics.jpg"
}
```

A series' `info.json` takes the same fields. Its people, tags and place are added to every video in the folder.

Chapters go in `<video name>.chapters.json` and show as "Skip to" buttons under the player:

```json
{"chapters": [{"time": "0:00", "title": "Welcome"}, {"time": "12:30", "title": "Questions"}]}
```

For a video in parts, add `"part": 2` to a chapter that is in part 2.

Collections are shelves you put together by hand. Copy `collections.example.json` to `collections.json` and edit it. Each collection lists videos by title, or uses a rule (`tag`, `person`, `role`, `series` or `year`), or both.

## Captions

`tools/captions.py` makes caption files for your videos. Screening Room already shows a `.vtt` or `.srt` file that sits next to a video as a subtitle track, so there is nothing to switch on in the site.

It makes captions three ways:

- **Auto**: captions in the words it hears.
- **Script**: you have the script (a play, a prepared talk, a service that follows a text). The captions use the script's wording, with the speaker's name where the speaker changes, timed from the recording. Parts that aren't in the script keep the words that were heard.
- **Borrow**: another recording of the same script already has a caption file. Its wording and line breaks are fitted to this recording's timing, so one caption file can serve every performance of the same script.

Each one starts with a listening step that writes down every word with its time:

```
python3 tools/captions.py listen "media/School Play/Friday night.mp4"
python3 tools/captions.py script "media/School Play/Friday night.mp4" --script play.txt
python3 tools/captions.py borrow "media/School Play/Saturday night.mp4" --from "media/School Play/Friday night.en.vtt"
python3 tools/captions.py auto   "media/Family Trip/Day 3 Tide Pools part 1.mp4" "media/Family Trip/Day 3 Tide Pools part 2.mp4"
python3 tools/captions.py checkpage "media/School Play"
```

Listening is the only step that needs anything installed: ffmpeg, and one of mlx-whisper (Apple silicon), faster-whisper or openai-whisper. The site itself still needs nothing. For a video in parts, give the parts in order. The script format is described at the top of `tools/captions.py`; a plain-text play from Project Gutenberg works as it is. If a narrator reads the stage directions aloud, add `--directions spoken`.

The tool never replaces a caption file it didn't write unless you pass `--force`. Each run writes its numbers to a `_captions` folder next to the videos (the site skips folders that start with `_`) and a line to `logs/captions.log`. `checkpage` makes a page with those numbers and a dozen moments per video to play and compare with the caption by ear. `python3 tools/captions.py selfcheck` runs the built-in checks without any audio.

### How well it works

Measured on fifteen public-domain readings of the Gettysburg Address by LibriVox volunteers: fifteen voices and paces, from under two minutes to three and a half, 41 minutes in all. One reading was captioned from the text of the speech. The other fourteen borrowed that caption file.

| | |
|---|---|
| Captioned from the text (1 reading) | All 3 paragraphs found. 96% of captions start within half a second of a word heard exactly as written. |
| Borrowed (14 readings) | 28 or 29 of the 29 source captions found in every reading. 95% to 100% of caption time in the source's wording. |
| Borrowed captions against captions made straight from the text | 338 of 403 lines could be paired by their words. Of those, the starts are within 0.5 s for 96% in the median reading (76% in the worst, 100% in the best) and within 1 s for at least 90% in every reading. |
| Words shown twice or out of order | 0 in all 15 readings |

These times are measured against the word times from the listening step. Nobody timed these captions by hand, so the table shows how closely the text's words follow the words that were heard, and it does not measure the listening step's own timing. The check page is there to judge that by ear.

Listening to the 41 minutes took about a minute and a half on an Apple silicon MacBook Pro with mlx-whisper's turbo model. Fitting the text and writing the caption files takes about a second per recording.

What it doesn't do yet: songs get no special handling, and a spoken introduction that isn't in the script comes out in the heard words, which can read choppily. Short lines spoken quickly can show for under a second.

### Try it on the demo readings

```
python3 tools/fetch_demo_readings.py
python3 tools/captions.py listen "demo-readings/The Gettysburg Address/"*.mp4
python3 tools/captions.py script "demo-readings/The Gettysburg Address/Read by AMB.mp4" --script demo-readings/_script/gettysburg-address.txt
python3 tools/captions.py borrow "demo-readings/The Gettysburg Address/Read by DJ.mp4" --from "demo-readings/The Gettysburg Address/Read by AMB.en.vtt"
python3 tools/captions.py checkpage "demo-readings/The Gettysburg Address"
```

The first line downloads about 17 MB from archive.org and makes each reading into a video with a title card. Then set `media_folder` to `demo-readings` and rebuild the index to watch them with captions.

The readings were published by LibriVox for the speech's 150th anniversary in 2013 and are in the public domain, as is the speech. `demo-readings/SOURCES.txt` lists each file's address and the licence archive.org reports for the item.

## Demo films

The screenshots above and the demo library use these films, which the Blender Foundation shares under Creative Commons Attribution licences:

- Big Buck Bunny, (c) copyright 2008, Blender Foundation / www.bigbuckbunny.org. Licensed under [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/).
- Elephants Dream, (c) copyright 2006, Blender Foundation / Netherlands Media Art Institute / www.elephantsdream.org. Licensed under [Creative Commons Attribution 2.5](https://creativecommons.org/licenses/by/2.5/).
- Tears of Steel, (CC) Blender Foundation / mango.blender.org. Licensed under [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/).

The excerpts and the two-part copy are cut from these films with no other changes. The chapter titles for Big Buck Bunny were written for this demo. Sintel isn't included because download.blender.org offers it only as MKV, which doesn't play in browsers. `demo-films/SOURCES.txt` lists where each file came from.

## Sharing it with friends

By default the site only answers on your own computer. To share it, run it on a computer or server you control that stays on, set `host` to `0.0.0.0` (or put it behind a web server you already run), and give your friends the address and the password. Use HTTPS if it is reachable from the internet, and set `cookie_secure` to `true` once it is. Everyone shares one password; writing a new one into `friend_password.txt` logs everyone out. Only share videos you have the right to share.

## Settings

`config.json` is made the first time the site starts. JSON has no comments, so here is what each setting does. Paths can be relative to the folder `config.json` is in.

| Setting | Default | What it does |
|---|---|---|
| `site_title` | `Screening Room` | The name at the top of every page |
| `media_folder` | `media` | The folder of videos to show |
| `data_folder` | `.` | Where the index, stills, logs, passwords and requests go |
| `collections_file` | `collections.json` | Your collections, if you make any |
| `host` | `127.0.0.1` | The address to listen on; `0.0.0.0` to let other computers reach it |
| `port` | `5570` | The port to listen on |
| `max_streams` | `6` | How many videos can play at once; past that, viewers see a "try again in a few minutes" page |
| `owner_name` | `Owner` | Your name on the site ("Owner's picks"); friends can't log in with it |
| `cookie_secure` | `false` | Set to `true` when the site is served over HTTPS |
| `ffmpeg`, `ffprobe` | `ffmpeg`, `ffprobe` | Where to find them, if they aren't on the usual path |

Logs go to `logs/app.log`: one line per request with the time, path, who, status and milliseconds, plus logins, requests, picks and streams. `tests/smoke_test.sh` and `tests/screens.sh` are the checks used while building it; they run against the sample library on a test port.

## Not in v1

Per-friend accounts and playlists, smaller copies for slow connections, and converting files on the fly.

## License

MIT. See [LICENSE](LICENSE).

---

Made by Sara Kay — [sarakay.me](https://sarakay.me)
