# Flash Studio MCP

An MCP server that slices with **your own Flash Studio, your own user presets, and any of your Flashforge printers**. It returns grams, print time, orientation advice and the head to use.

It is the Flash Studio edition of [orcamcp](https://github.com/rexcacayo/orcamcp), with support for multi-head printers such as the Creator 5 Pro.

> **Status.** Verified with real slices on Flash Studio 1.7.25, checking the line widths and the tool in the G-code: Adventurer 5M Pro (0.4), Creator 5 Pro with four equal nozzles, and Creator 5 Pro with mixed nozzles (0.25, 0.4, 0.6 and 0.8). G-code from this server has not been printed yet: preview it in Flash Studio before the first print.

This is an independent project. It is not affiliated with Flashforge.

## What it does

- **Uses your own presets**, including those that inherit from system presets.
- **Knows the four heads.** On a printer with mixed nozzles (for example 0.25-0.4-0.6-0.8) it picks the head whose nozzle matches the filament preset, and refuses a preset tuned for a nozzle that is not installed.
- **Merges inherited values.** Flash Studio's command line does not follow preset inheritance, so the server hands it complete presets, without your printer's network details.
- **Is safe.** It works on a private copy of your presets. It never writes to the Flash Studio folder, never overwrites files and never sends anything to a printer.

## Tools

| Tool | What it does |
|---|---|
| `check_setup` | Finds Flash Studio, reads your presets and slices a 10 mm test cube without saving it. |
| `list_printers` | Your printers, with the nozzle of each head and how many presets fit each one. |
| `set_printer` | Chooses the active printer and remembers it. |
| `list_profiles` | Your printer, process and filament presets, optionally only those compatible with a printer. |
| `slicing_guide` | The questions to ask, in order, for a guided slicing session. |
| `analyze_model` | Overhangs, bed contact and height of an STL in 6 orientations. |
| `model_info` | Size, volume and closed-mesh check, without slicing. STL and 3MF are read directly (the slicer is not launched). |
| `slice` | Slices one or more files with one filament. Options: `head`, `copies`, rotation, `supports`, `save_to`. |
| `slice_advice` | Slices your choice and the alternatives worth trying, then advises. |
| `slice_folder` | Slices every model in a folder and writes a CSV. |
| `compare_printers` | Slices the same model on several printers and compares grams and time. |

## Requirements

- Windows with [Flash Studio Desktop](https://www.flashforge.com/pages/flash-studio-desktop).
- At least one **user** printer preset saved in Flash Studio.

## Install

### Desktop app with `.mcpb` extensions

1. Download `flashstudio-mcp-<version>.mcpb` from [Releases](https://github.com/rexcacayo/flashstudiomcp/releases).
2. In the app, go to *Settings → Extensions → Advanced settings → Install extension* and choose the file.
3. Leave the fields empty to auto-detect Flash Studio.
4. Ask for `check_setup`.

### Other MCP clients

```json
{
  "mcpServers": {
    "flashstudio": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/rexcacayo/flashstudiomcp", "flashstudio-mcp"],
      "env": { "ORCA_MCP_SLICER": "flashstudio" }
    }
  }
}
```

`ORCA_MCP_SLICER` is required here: without it the server looks for OrcaSlicer.

## Configuration

All variables are optional except the first one.

| Variable | Meaning |
|---|---|
| `ORCA_MCP_SLICER` | `flashstudio` |
| `ORCA_MCP_ORCA_EXE` | Path to `flash studio.exe` |
| `ORCA_MCP_ORCA_DATA` | Data folder (default `%APPDATA%\Orca-Flashforge`) |
| `ORCA_MCP_DEFAULT_PRINTER` | Default printer preset, or part of its name |
| `ORCA_MCP_WORKDIR` | Private working folder |
| `ORCA_MCP_TIMEOUT_MIN` | Maximum minutes per model (30) |

## Limits

- One filament per slice. Multicolor plates are not supported yet.
- Only the Windows build is auto-detected.
- Grams and hours are the slicer's own estimates.
- With mixed nozzles, Flash Studio's command line sizes the lines with the nozzle of head 1. To avoid it, the server gives all heads the data of the head in use, for that slice only. The G-code therefore lists that nozzle for every head. Your presets are not changed.
- With one filament, supports and any part a process assigns to another head are printed with the chosen head, and `adjusted` says so.
- On multi-head printers, the server reads the wall and infill width in the G-code and discards the result if it was computed for another nozzle.
- If a four-head slice fails, the result is estimated as a single-head printer with the same nozzle, and the reply says so. No G-code is saved in that case.

## License

MIT
