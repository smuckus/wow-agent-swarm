// What VMaNGOS's GridMap class needs from the rest of the server, for
// gridmap_vmangos.h (see extract_gridmap.sh): its integer types, the map file
// layout (GridMapDefines.h, unchanged) and logging (a no-op here).
#pragma once
#include <cstdio>
#include <cstring>
#include <cmath>
#include "Platform/Define.h"
#include "Maps/GridMapDefines.h"
#include "Log.h"

// From VMaNGOS src/shared/Util.h, which pulls in much more.
template <class T>
static void IgnoreResult(T const&) {}
