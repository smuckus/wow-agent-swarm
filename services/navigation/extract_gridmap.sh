#!/bin/sh
# Builds gridmap_vmangos.h/.cpp from VMaNGOS's GridMap.h/.cpp and GridDefines.h: the
# GridMap class (the server's reader for terrain heightmaps, maps/*.map) and the grid
# size constants, copied verbatim. The rest (TerrainInfo, TerrainManager, and
# GridMap::getLiquidStatus, which reads game data tables) is tied to the running
# server and left out. The cut points are VMaNGOS's own declarations; the build pins
# the VMaNGOS commit, and the script fails if they are not found.
set -eu
src="$1"   # VMaNGOS checkout
out="$2"   # output directory

h="$src/src/game/Maps/GridMap.h"
g="$src/src/game/Maps/GridDefines.h"
c="$src/src/game/Maps/GridMap.cpp"

class_decl=$(sed -n '/^class GridMap$/,/^};$/p' "$h")
defines=$(grep -E '^#define (MAX_HEIGHT|INVALID_HEIGHT|INVALID_HEIGHT_VALUE|MAX_FALL_DISTANCE|DEFAULT_HEIGHT_SEARCH|DEFAULT_WATER_SEARCH) ' "$h")
grid=$(grep -E '^#define (MAX_NUMBER_OF_GRIDS|SIZE_OF_GRIDS|CENTER_GRID_ID|CENTER_GRID_OFFSET|MAP_RESOLUTION|MAP_SIZE|MAP_HALFSIZE) ' "$g")
impl=$(sed -n '/^char const\* MAP_MAGIC /,/^GridMapLiquidStatus GridMap::getLiquidStatus/p' "$c" | sed '$d')

[ -n "$class_decl" ] && [ -n "$impl" ] && [ "$(printf '%s\n' "$defines" | wc -l)" -eq 6 ] \
    && [ "$(printf '%s\n' "$grid" | wc -l)" -eq 7 ] || {
    echo "extract_gridmap.sh: GridMap not found where expected in $src" >&2
    exit 1
}

{
    echo "// Generated from VMaNGOS src/game/Maps/GridMap.h by extract_gridmap.sh (GPLv2)."
    echo "#pragma once"
    echo "#include \"gridmap_prelude.h\""
    printf '%s\n' "$grid"
    printf '%s\n' "$defines"
    echo
    printf '%s\n' "$class_decl"
} > "$out/gridmap_vmangos.h"

{
    echo "// Generated from VMaNGOS src/game/Maps/GridMap.cpp by extract_gridmap.sh (GPLv2)."
    echo "#include \"gridmap_vmangos.h\""
    echo
    printf '%s\n' "$impl"
} > "$out/gridmap_vmangos.cpp"
