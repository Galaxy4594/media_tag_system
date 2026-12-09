# Media Tag System (Foto Falcon)

## Usage
- Bookmarks are stored in `config.kdl`
- Enter toggles between gallery view and media/fullscreen view when selected on an image or video
- Files or folders can be dragged in to enter them or look at the file

## Build Requirements

- CMake
- Python 3 (standard library only, no pip packages required)
- Git

### Windows
- Visual Studio 2022+

### Linux
- libmpv
- SDL3
- freetype

## Building

### Windows
1. Download and build thirdparty dependencies (Release by default; pass `--all-configs` for Debug/RelWithDebInfo too):
   ```cmd
   cd thirdparty
   thirdparty.bat
   cd ..
   ```
2. Configure and build the project:
   ```cmd
   cmake_run.cmd
   ```
   (Or run `cmake -B build .` and open `build/foto_falcon.sln` / `.slnx` in Visual Studio.)

### Linux
1. Download and build thirdparty dependencies:
   ```bash
   cd thirdparty
   ./thirdparty.sh
   cd ..
   ```
2. Configure and build:
   ```bash
   cmake -B build .
   cmake --build build --config Release --parallel
   ```

The compiled binaries will be in the `out/` folder, ready to run.
