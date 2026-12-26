// Ground height from the server's own data and code (GPLv2, see ../LICENSE).
//
// The server puts creatures on the ground with TerrainInfo::GetHeightStatic, which
// combines two sources: the terrain heightmaps (maps/*.map, read by VMaNGOS's GridMap
// class) and the collision models of buildings, bridges, caves and the like
// (vmaps/*, read by VMaNGOS's vmap library). This file loads both exactly as the
// server does (TerrainInfo::LoadMapAndVMap) and answers with the same logic, so a
// client standing where this says is standing where the server would put it.

#pragma once

#include <algorithm>
#include <cmath>
#include <array>
#include <filesystem>
#include <memory>
#include <mutex>
#include <string>

#include "VMapManager2.h"
#include "gridmap_vmangos.h"

class Terrain
{
public:
    Terrain(std::filesystem::path data_dir, unsigned map_id)
        : data_dir_(std::move(data_dir)), map_id_(map_id)
    {
        vmaps_.setEnableHeightCalc(true);
    }

    // The ground or floor under (x, y), searching down from a little above z, as
    // TerrainInfo::GetHeightStatic does. Returns INVALID_HEIGHT_VALUE if there is none.
    float height(float x, float y, float z, float max_search = DEFAULT_HEIGHT_SEARCH)
    {
        std::lock_guard<std::mutex> guard(lock_);

        // Adapted from VMaNGOS TerrainInfo::GetHeightStatic (src/game/Maps/GridMap.cpp,
        // commit pinned in the Dockerfile); only the grid and vmap manager access differ.
        float mapHeight = VMAP_INVALID_HEIGHT_VALUE;
        float vmapHeight = VMAP_INVALID_HEIGHT_VALUE;
        float maxSearchDist = max_search;

        float z2 = z;
        if (maxSearchDist != MAX_FALL_DISTANCE)
            z2 += 2.0f;

        if (GridMap* gmap = grid(x, y))
            mapHeight = gmap->getHeight(x, y);

        if (mapHeight > INVALID_HEIGHT && z2 - mapHeight > maxSearchDist)
            maxSearchDist = z2 - mapHeight + 1.0f;

        vmapHeight = vmaps_.getHeight(map_id_, x, y, z2, maxSearchDist);
        if (vmapHeight <= INVALID_HEIGHT)
            vmapHeight = vmaps_.getHeight(map_id_, x, y, z2, 10000.0f);
        if (vmapHeight <= INVALID_HEIGHT && mapHeight > z2 && std::abs(z2 - mapHeight) > 30.f)
            vmapHeight = vmaps_.getHeight(map_id_, x, y, z2, -maxSearchDist);
        if (vmapHeight <= INVALID_HEIGHT && mapHeight > INVALID_HEIGHT && z2 < mapHeight)
            vmapHeight = vmaps_.getHeight(map_id_, x, y, mapHeight + 2.0f, DEFAULT_HEIGHT_SEARCH);

        if (vmapHeight > INVALID_HEIGHT)
        {
            if (mapHeight > INVALID_HEIGHT)
            {
                if (z + 1.0f < mapHeight || vmapHeight > mapHeight)
                    return vmapHeight;
                return mapHeight;
            }
            return vmapHeight;
        }
        return mapHeight;
    }

    // Test static collision and crossings of the terrain surface. A ray entirely
    // below the heightfield may be inside a cave. A hole interrupts the surface.
    bool clear(float x, float y, float z, float tx, float ty, float tz)
    {
        std::lock_guard<std::mutex> guard(lock_);
        const int steps = std::max(2, int(std::ceil(std::hypot(tx - x, ty - y))));
        bool previous = false, above = false;
        for (int i = 0; i <= steps; ++i)
        {
            const float t = float(i) / steps;
            const float sx = x + t * (tx - x), sy = y + t * (ty - y);
            auto* tile = grid(sx, sy);
            if (!tile) return false;
            const float floor = tile->getHeight(sx, sy);
            if (floor <= INVALID_HEIGHT) {
                previous = false;
                continue;
            }
            const bool current = z + t * (tz - z) >= floor;
            if (previous && current != above) return false;
            previous = true;
            above = current;
        }
        return vmaps_.isInLineOfSight(map_id_, x, y, z, tx, ty, tz, false);
    }

private:
    // As TerrainInfo::GetGrid and LoadMapAndVMap: the grid indices are swapped
    // relative to x and y, and a grid's heightmap and collision models load together.
    GridMap* grid(float x, float y)
    {
        int gx = static_cast<int>(32 - y / SIZE_OF_GRIDS);
        int gy = static_cast<int>(32 - x / SIZE_OF_GRIDS);
        if (gx < 0 || gx >= MAX_NUMBER_OF_GRIDS || gy < 0 || gy >= MAX_NUMBER_OF_GRIDS)
            return nullptr;
        auto& slot = grids_[gx][gy];
        if (!slot)
        {
            slot = std::make_unique<GridMap>();
            char name[32];
            std::snprintf(name, sizeof(name), "%03u%02u%02u.map", map_id_, gy, gx);
            slot->loadData((data_dir_ / "maps" / name).c_str());  // a missing file leaves a flat, invalid grid
            vmaps_.loadMap((data_dir_ / "vmaps").c_str(), map_id_, gx, gy);
        }
        return slot.get();
    }

    std::filesystem::path data_dir_;
    unsigned map_id_;
    std::mutex lock_;
    VMAP::VMapManager2 vmaps_;
    std::array<std::array<std::unique_ptr<GridMap>, MAX_NUMBER_OF_GRIDS>, MAX_NUMBER_OF_GRIDS> grids_;
};
