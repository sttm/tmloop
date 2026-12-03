# TM Loop for a-Shell

## Установка на iPhone или iPad

1. Установите [a-Shell mini из App Store](https://apps.apple.com/us/app/a-shell-mini/id1543537943). Откройте приложение и создайте папку для луперов.

   ```sh
   mkdir -p ~/Documents/swf
   ```

2. Скачайте [TM-Loop.zip](https://github.com/sttm/tmloop/releases/download/v0.1.0/TM-Loop.zip) и распакуйте архив в приложении **Файлы**.
3. Переместите файл `tmloop` и папку `tmloop_source` в **Файлы → На моём iPhone → a-Shell mini**. Оставьте их рядом. На iPad откройте **На моём iPad**.
4. Положите свой `looper.swf` в папку `swf` внутри папки приложения. Туда же можно добавлять другие файлы `.swf` и `.lpak`.
5. Вернитесь в a-Shell mini, установите команду `tmloop` и запустите её.

   ```sh
   mkdir -p ~/Documents/bin
   cp ~/Documents/tmloop ~/Documents/bin/tmloop
   chmod +x ~/Documents/bin/tmloop
   tmloop
   ```

6. При первом запуске выберите папку `swf`. Готово. Для следующих запусков достаточно команды `tmloop`.

## About

TM Loop is a scratch-looper player for iPhone and iPad that runs in [a-Shell](https://github.com/holzschu/a-shell) or a-Shell mini. It plays the audio inside Flash SWF and LPAK loopers and keeps the library in a folder you choose.

- Browse by cover art or in a list. Sort loops by track number, BPM, or musical key.
- Loop audio with the screen locked. Use the iOS media controls to pause, resume, or switch tracks.
- Change speed and pitch together, like on a turntable. BPM on the Lock Screen reflects the current speed.
- Analyze BPM and key on device. Results are cached across launches.
- Browse and preview on Tablist, then save an available looper as a local LPAK.

## Install

Download `TM-Loop.zip` from **Releases**. Extract it into **Files → On My iPhone → a-Shell**. Keep the executable `tmloop` beside the `tmloop_source` folder.

Run `~/Documents/tmloop` from a-Shell. To launch with just `tmloop` from any folder, install the executable in `~/Documents/bin`.

```sh
mkdir -p ~/Documents/bin
cp ~/Documents/tmloop ~/Documents/bin/tmloop
chmod +x ~/Documents/bin/tmloop
tmloop
```

The first launch checks the Python and FFmpeg supplied by a-Shell and the bundled Mutagen, Essentia, and Rubber Band files before asking for the folder containing your SWF and LPAK loopers. Update a-Shell to update its runtime, and replace the TM Loop files from a new ZIP to update bundled components. The library and the app can live in separate folders.

| Command | Action |
| --- | --- |
| `tmloop` | Open the saved library |
| `tmloop -r` | Choose another library folder |
| `tmloop -p` | Use and save the current folder |
| `tmloop -u` | Recheck dependencies and show versions without opening the player |
| `tmloop -h` | Show usage |

In **Library**, use **Coverflow** to browse artwork or **List** to see the library in one column. Tap a cover or a row to open a looper. Use the sort icon beside **Loops** to sort by original loop number, ascending BPM, or musical key. Key sorting starts at C and follows chromatic order, with major before minor for each tonic. Loops with missing estimates appear last. The previous and next controls use the same order.

The **Speed** slider behaves like a turntable. Higher speeds raise pitch and lower speeds lower pitch. Tap the value to reset to `1.00×`. Native playback responds immediately. When the slider settles, Rubber Band R3 prepares a PCM loop with the same speed and pitch relationship. Once ready, that PCM loops natively, including with the screen locked. Processing pauses when the interface is hidden, while native playback continues.

At `1.00×`, playback uses the original PCM without Rubber Band. Enable **Reset speed when switching loops** in **Settings** to return to `1.00×` whenever you select a different loop or skip with the lock screen controls.

The list shows the original BPM and key. The mini player shows the BPM adjusted for playback speed. Opening a looper from the library checks the cache and analyzes only loops with missing results. Essentia stores estimates in `Documents/.tmloop/analysis`.

The library reads embedded MP3 and PCM audio from FWS, CWS, and ZWS files, and reads track names, saved loop points, and artwork from Looper Player `.lpak` archives. A matching JPG, PNG, or GIF beside the looper can supply the cover. Larger covers are resized for display.

In **Tablist**, paste a looper link and tap **Download Looper**, or tap **Open Tablist** to browse the site. Use its search and player to find and preview loopers. Complete any site verification in that same browser. On a `/looper/…` or `/node/…` page, **Download Looper** closes the browser and shows download progress in TM Loop. **Done** returns to TM Loop at any time. **Show in library** locates the LPAK. An existing LPAK with the same Tablist source or node ID is reused.

**Open Tablist** returns to the same page, scroll position, and browser history during the current TM Loop session. **Reload** refreshes the page if needed.

TM Loop pauses library BPM/key analysis when you enter the **Tablist** tab. Browsing and previewing use the site's player. TM Loop starts preparing the LPAK and downloading its media when you tap **Download Looper**.

**Download log** opens automatically for each import. Use **Copy log** to share the current attempt, including HTTP status, WebKit loading state, and Firestore response counts.

If playback or a download stops responding, reproduce it, then use **Settings → Save diagnostic report**. Share `TM-Loop-Report.json` from **Files → On My iPhone → a-Shell → tmloop_source**. If the interface is frozen, share `TM-Loop-Diagnostics.txt` from the same folder. The player writes this file as it runs, and the file survives a restart. The report records import and playback checkpoints and command timing.

Use **Settings → Exit** to end the session. To check lock screen controls, play a loop, lock the screen, and try Next.

## Bundled components

The `analysis` directory includes the Essentia.js build used by TMPlay, its licence, and the integration code. Upstream sources are available from [Essentia.js](https://github.com/MTG/essentia.js) and [Essentia](https://github.com/MTG/essentia). The `audio-dsp` directory contains [Rubber Band WASM provenance and licensing information](audio-dsp/README.md).

The `vendor` directory includes [Mutagen](https://github.com/quodlibet/mutagen) for reading LPAK audio metadata. Its licence is bundled with the source.
