# Audio Audition

Native desktop app for testing multiple songs against the same local video clip.

## What it does

- Load one local video file into an embedded player.
- Preview the video and capture clip start or end from the current playhead.
- Load a folder of songs into a playlist.
- Read each song's genre metadata and offer an `All Genres` filter plus one option for each genre found.
- Mark songs as possibilities during a first pass, then switch to a second-pass view that only shows those saved candidates.
- Save a separate start offset for each individual song.
- Show a waveform above a single song playhead slider.
- Let the playhead slider seek through the song without auto-resuming if playback is paused.
- Set a new per-song start point from the current playhead.
- Restart the video clip and current song from that saved per-song start point with `Sync`.
- Resume video and song playback from the current video position and song playhead with `Play`.
- Move to the previous or next song and restart the same clip for quick comparison.

## Run it

```powershell
.\.venv\Scripts\python.exe main.py
```

If your shell already resolves `python` correctly, `python main.py` also works.

## How to use it

1. Click `Load Video File`.
2. Use `Preview Video` and the timeline slider to find the part you want.
3. Set `Clip start`, and optionally enable `Stop clip at an end point`.
4. Click `Load Music Folder`.
5. Use the `Genre Filter` menu to show all songs or only one discovered genre.
6. Leave `Pass View` on `All Songs` for the first pass, and check `Keep this song for the second pass` when a track feels promising.
7. Switch `Pass View` to `Possibilities Only` when you want to audition just the saved candidates.
8. Select a track, then set `Song start` with the field. That start point is remembered for that song.
9. Use the waveform and `Playhead` slider to move through the song. If playback is already paused, moving the slider keeps it paused at the new playhead location.
10. Click `Set Start Point Here` to save the current playhead position as that song's start point.
11. Click `Sync` whenever you want the clip and song to restart from the saved song start point.
12. Click `Play` or press `Space` to resume from the current video position and current song playhead.
13. Optionally click `Preview Song`.
14. Use `Previous Song` or `Next Song` to compare tracks.

## Notes

- Video audio is muted by default during sync playback so it does not clash with the music.
- Keyboard shortcuts: `Space` plays or pauses, `Left` selects the previous song, `Right` selects the next song.
- Supported audio discovery is recursive inside the chosen folder.
- Songs without readable genre metadata are grouped under `Unknown`.
