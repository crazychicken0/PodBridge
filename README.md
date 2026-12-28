# PodBridge

An iTunes replacement for the iPod nano 7th gen (primary) and nano 2nd gen, for Windows. It syncs your music,
videos, audiobooks and playlists both ways, edits the iPod's database directly (no iTunes needed), and has
[Downtify](https://github.com/henriquesebastiao/downtify) built in for downloading from Spotify / YouTube /
YouTube Music. The UI is a local web page at http://127.0.0.1:8737.

> **Personal use only.** Respect the terms of the services and the copyright of what you download.
> PodBridge writes to your iPod's database (backed up first, every time), but it comes with no warranty:
> keep your own backup of anything you can't replace.

## Setup

Needs Windows, [uv](https://docs.astral.sh/uv/), git, ffmpeg and [Deno](https://deno.com/) on PATH (Deno lets yt-dlp decode YouTube audio) and Node.js (only for Downtify's own web UI).

```
git clone https://github.com/crazychicken0/PodBridge.git
cd PodBridge
setup.bat
```

Or download the ZIP from GitHub, extract it and double-click **setup.bat**. It creates the Python environment in
`%USERPROFILE%\PodBridge` and installs Downtify; re-run it any time to update. If it stops, it names the tool that's
missing: install it and run it again. Then double-click **PodBridge.vbs** to start. To run it hidden at Windows
sign-in, so plugging in the iPod always syncs, run `install-startup.bat` once.

**macOS / Linux** (tentative and barely tested: written without access to a Mac and not yet run on real
hardware, so expect rough edges; please report problems): install the tools (macOS:
`brew install uv git ffmpeg deno node`), run `./setup.sh`, then start with `./PodBridge.command` (double-click
works in Finder; Ctrl-C quits). On a Mac, run `./install-startup-mac.sh` once to start it hidden at login.
iPods are found under `/Volumes` (Linux: `/media`, `/run/media`, `/mnt`) and ejected with `diskutil`; deleted
songs go to the Trash. There is no tray icon outside Windows. The iPod features are developed on Windows.

## What it does

- **Music player**: listen to your library in PodBridge. Press **Play** or **Shuffle** above the song list or a
  playlist, or the ▶ on a song's cover. The bar at the bottom has shuffle, repeat (off, all, this song), seek and
  volume. Right-click a song (or **⋯**) for *Play next* and *Add to queue*; the queue button shows what's coming,
  where you can jump to, remove or drag songs. Keys: Space plays / pauses, Ctrl+←/→ skip, Ctrl+↑/↓ volume, and the
  keyboard's media keys work. The queue survives a reload. Closing the PodBridge tab stops the music. Formats the
  browser can't play (ALAC, AIFF) are converted on the fly with ffmpeg.
- **Search**: type a song, artist or album into the download box instead of a link. Results come from
  YouTube Music; songs already in your library are marked. Click **Download**, or tick several and choose
  **Download selected**.
- **Downloads**: paste a Spotify or YouTube song, album or playlist link. Downtify (pinned to release 3.14.0,
  running locally on 127.0.0.1:8738) saves MP3 320 kbps files into `Music\PodBridge\Downtify`.
- **Metadata**: each song carries its title, artist, album, album artist, year, genre, track/disc numbers,
  embedded cover art and embedded lyrics. Anything missing is filled in from a `.lrc` or `cover.jpg` file next to the
  song, then online from LRCLIB (lyrics) and the iTunes Search API (cover, year, album info).
  Time-synced lyrics are converted to plain text, because that's what the iPod shows.
  **Check metadata** (above the song list) compares every song not checked before with the iTunes Store and LRCLIB.
  It suggests missing cover art, year, genre and lyrics, and also fixes misspelled titles/artists and wrong albums
  (for example a made-up album name instead of the real release). Nothing is written straight away: a
  **review slideshow** shows each song's current values next to the suggestion, with the store match and both covers.
  Untick any field you don't want, then press **Change** (Enter) or **Keep original** (K). Songs you've reviewed
  aren't checked again unless the file changes. You can also tick songs and choose *Check metadata* for just those.
  The store allows about one lookup every 3 seconds, so a first full check of ~300 songs takes 15–20 minutes;
  suggestions appear in the slideshow while it runs. Remixes, live takes and karaoke versions are never matched.
  Changes go to the library files, and the next sync updates the copies already on the iPod (see below).
- **Editing metadata by hand**: open a song and choose **Edit metadata** to change its title, artist, album, album
  artist, genre, year, track and disc numbers, lyrics and cover art (any field you empty is removed from the song).
  Tick several songs and choose **Edit metadata** in the selection bar to set the same artist, album, genre, etc. on
  all of them; only the fields you fill in change. Hand-edited songs aren't picked up by *Check metadata* again.
- **Edits reach the iPod**: whenever a song's tags, lyrics or cover change in the library (by hand, by the review
  slideshow or by the online fill), the next sync re-creates that song on the iPod: the old copy goes, the new one
  takes its place in the same playlists and keeps its play count and rating. Songs on the iPod that already differ
  from the library (edited before this existed) are brought up to date on the first sync.
- **Playlists**: the Library's *Playlists* tab creates, renames, reorders (drag ⠿ or use ↑/↓) and deletes playlists.
  To add songs, tick them in *Songs* and choose *Add to playlist*, or use the button in a song's details.
  Playlists sync both ways with each iPod (nano 7G: SQLite library and iTunesCDB; nano 2G: iTunesDB):
  - New playlists on either side are copied to the other.
  - Whichever side was changed since the last sync wins. If both sides changed, PodBridge's version wins.
  - Deleting a playlist in PodBridge removes it from the iPod at the next sync. The songs stay.
  - Smart, Genius and built-in lists are left alone.
- **Two-way sync** whenever an iPod is plugged in, and again whenever new songs land while it's still connected:
  - library → iPod: songs not on the iPod are added (nano 7G: converted to MP3 if needed, written into the
    SQLite library with the hashAB signature, and the cover art written to the ArtworkDB).
  - iPod → library: songs only on the iPod are copied to `Music\PodBridge\From iPod\Artist\Album`.
  - Nothing is ever deleted by a sync. A song you delete from the library is not copied back from the iPod.
- **Removing from the iPod**: *Remove from iPod* (in a song's or video's details, on an audiobook's row, or for
  ticked songs in the selection bar) deletes the item from the iPod at the next sync: the file, its database
  entries (SQLite library and iTunesCDB) and its place in playlists. The copy in your PodBridge library stays, and
  isn't sent to that iPod again; its iPod tag shows *removing* until the sync, then *off iPod*. *Put back on iPod*
  undoes it. The iPod database is backed up first, as for every change.
- **Audiobooks (nano 7G)**: the Library's *Audiobooks* tab takes uploaded files (button or drag and drop; MP3, M4B,
  M4A, AAC, FLAC, OGG, Opus or WAV, one file per book). The book title comes from the album tag (else the title tag,
  else the file name) and the author from the album artist or artist. Books are kept in
  `Music\PodBridge\Audiobooks\<author>\` and the next sync puts them on the iPod under Music → Audiobooks (converted to
  96 kbps MP3 if they aren't MP3 already, which can take a few minutes for a long book). They're left out of
  shuffle and the iPod remembers where you stopped. Audiobooks that are only on the iPod are copied into the library.
- **Videos (nano 7G)**: the "Videos for the nano 7G" card takes a YouTube video or playlist link (added as a
  Movie or Music video), or lets you browse your Jellyfin server's movies and TV shows (whole movies, single
  episodes or whole seasons). Every video is converted to what iTunes itself put on this iPod: `.m4v`,
  H.264 Baseline 3.0, up to 640×480 at 30 fps (normally 640×360), about 1.2 Mbit/s, with stereo AAC. Each
  one is tagged with its title, year, description, poster or thumbnail, and show/season/episode, then saved under
  `Music\PodBridge\Videos\{YouTube,Movies,TV Shows,Music Videos}`. The next sync puts it in the iPod's Movies,
  Music Videos or TV Shows menu. Jellyfin needs its address and an API key (Jellyfin → Dashboard → API Keys)
  in Settings. Jellyfin is first asked to shrink the video on the server, so downloads stay small; if that fails,
  PodBridge downloads the original and converts it locally. Videos aren't sent to the nano 2G, which can't play them.
- **Apps (NanoApps, nano 7G)**: the Library's *Apps* tab installs homebrew apps for the iPod nano 7G running
  [NanoApps](https://github.com/nfzerox/NanoApps), either from [napps.store](https://napps.store) (browse by category
  or search, tap an app for its description, then **Install**) or from a local ZIP / RAR / 7z / tar file
  (**Install from file…**). Packages are kept in `Music\PodBridge\Apps` and copied to the iPod at the next sync:
  `.nanoapp` folders go to `/Apps`, extra data folders to `/Data`. Updates replace the app but never overwrite files
  already in `/Data` or `/Library` (saves, game files). *Your apps* lists PodBridge's apps plus every app already on
  the connected iPod. *Uninstall* removes an app from the iPod but keeps it in PodBridge (at the next sync;
  *Reinstall* puts it back); for apps that only exist on the iPod it deletes the app folder right away, after a
  confirmation. *Delete* removes an app from PodBridge and every iPod it's on. If a new app doesn't appear on the
  iPod, eject it, then open Settings and go Home (or restart the iPod), and check later Home Screen pages. The
  firmware only looks for new apps then. Apps are copied byte for byte from the package, so an app that still
  doesn't show is a problem with that app's build or your NanoApps version, which PodBridge can't fix. Packages are unpacked safely
  (nothing can land outside Apps/Data/Library/iOS), but apps on napps.store are community-made and run on your
  iPod, so install what you trust. PodBridge doesn't flash firmware: NanoApps itself (a custom firmware, installed
  with iTunes or Apple Devices, plus four folders on the iPod) must already be set up; the tab links the
  [guide](https://github.com/nfzerox/NanoApps#download-and-install-nanoapps) and shows whether each connected iPod has it.
- **PodBridge Companion (nano 7G, NanoApps)**: a NanoApp from [PodBridge-Companion](https://github.com/crazychicken0/PodBridge-Companion),
  listed as "PodBridge" on the iPod's Home Screen. It never touches the iPod's databases: it lets you remove songs, edit
  their details and rename or delete playlists on the iPod itself, and writes those changes to a list in
  `Data/PodBridge/` on the iPod. The next sync applies them like changes made in PodBridge: removed songs come off the
  iPod and stay in your library; edits go into the library file and are then copied back to the iPod; playlist changes
  are carried to PodBridge's playlists. Every sync also writes the iPod's song and playlist lists for the app, plus a
  status file with how its changes went (the last sync's summary in PodBridge shows the counts). The file formats are
  documented in `podbridge/companion.py`; the app and PodBridge must agree on them. This only runs when NanoApps is installed.
- The iPod's database files are backed up before every write. The last 5 backups are kept in `%USERPROFILE%\PodBridge\backups`.
- Click **Eject** before unplugging.

## Planned features

- **Separate libraries for two iPods**: keep a different set of songs on each iPod, so syncing one never adds
  the other's music to it (for example per-iPod song and playlist selections, instead of one library shared by all).

## Files

- Code: this folder (`podbridge/`)
- App data: `%USERPROFILE%\PodBridge` (venv, downtify, settings.json, state.db, logs, backups)
- Library: `%USERPROFILE%\Music\PodBridge` (changeable in Settings)

## If the nano 7G isn't recognised

The nano 7G's database is signed with the iPod's FireWire GUID, which PodBridge reads from the USB disk serial.
If that fails, open Device Manager → Disk drives → Apple iPod → Details → *Device instance path*. Copy the
16 hex digits after `\` and enter them in Settings as `E=000A27...` (using your iPod's drive letter).

## Credits

iPod database code: [ipodsync](https://github.com/buldiei/ipodsync) (MIT, nano 6G/7G + hashAB) and
[pygpod](https://pypi.org/project/pygpod/) (classic iTunesDB). Downloads: [Downtify](https://github.com/henriquesebastiao/downtify).
