// Navigation service: walkable paths and ground heights for headless clients.
//
// A 1.12 server trusts the positions clients send, so headless clients have to
// find walkable paths and the ground themselves, as a real client does from its
// own data. This service loads what the server's extractors generated from the
// game client (DATA_DIR: maps/, vmaps/, mmaps/) once for all clients:
// - routes come from the navigation meshes (mmaps) with VMaNGOS's Detour, and
// - heights come from the terrain and collision models with VMaNGOS's own code
//   (terrain.h), as the server places creatures; each route point is put on the
//   ground the same way (VMaNGOS PathInfo::BuildPointPath does this for creatures).
//
// Endpoints (JSON):
//   GET  /health
//   POST /path    {"map":0,"start":[x,y,z],"end":[x,y,z],"step":2.0}
//                 -> {"status":"complete"|"partial"|"no_path","points":[[x,y,z],...],"length":L}
//   POST /nearest {"map":0,"point":[x,y,z],"search":[5,10,5]}
//                 -> {"found":true,"point":[x,y,z]}            (nearest point on the mesh)
//   POST /sight   {"map":0,"eye":[x,y,z],"targets":[[x,y,z],...]}
//                 -> {"clear":[true,false,...]} in request order
//   POST /height  {"map":0,"point":[x,y,z],"search":10}
//                 -> {"found":true,"z":Z}       (the ground or floor under the point)
//
// Coordinates are WoW world coordinates (x, y, z); Detour stores (y, z, x).
// The Detour sources are VMaNGOS's patched copy (64-bit polygon references),
// which the mmap tiles require.

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "DetourCommon.h"
#include "DetourNavMesh.h"
#include "DetourNavMeshQuery.h"
#include "httplib.h"
#include "nlohmann/json.hpp"
#include "terrain.h"

namespace fs = std::filesystem;
using json = nlohmann::json;

namespace {

constexpr uint32_t kMmapMagic = 0x4d4d4150;  // 'MMAP'
constexpr uint32_t kMmapVersion = 6;
constexpr int kMaxPolys = 4096;
constexpr int kMaxNodes = 65535;

// NavTerrain flags from VMaNGOS's MoveMapSharedDefines.h.
constexpr unsigned short kNavGround = 0x01;
constexpr unsigned short kNavMagma = 0x02;
constexpr unsigned short kNavSlime = 0x04;
constexpr unsigned short kNavWater = 0x08;
constexpr unsigned short kNavSteepSlopes = 0x10;

struct MmapTileHeader {
  uint32_t mmapMagic;
  uint32_t dtVersion;
  uint32_t mmapVersion;
  uint32_t size;
  uint32_t usesLiquids;
};

struct Vec3 {
  float x, y, z;
};

json to_json(const Vec3& v) { return json::array({v.x, v.y, v.z}); }

Vec3 vec_from(const json& j) {
  if (!j.is_array() || j.size() != 3) throw std::runtime_error("expected [x, y, z]");
  return {j[0].get<float>(), j[1].get<float>(), j[2].get<float>()};
}

// WoW (x, y, z) <-> Detour (y, z, x)
void to_detour(const Vec3& v, float* out) {
  out[0] = v.y;
  out[1] = v.z;
  out[2] = v.x;
}
Vec3 from_detour(const float* p) { return {p[2], p[0], p[1]}; }

float distance(const Vec3& a, const Vec3& b) {
  return std::sqrt((a.x - b.x) * (a.x - b.x) + (a.y - b.y) * (a.y - b.y) + (a.z - b.z) * (a.z - b.z));
}

class MapMesh {
 public:
  ~MapMesh() {
    if (query_) dtFreeNavMeshQuery(query_);
    if (mesh_) dtFreeNavMesh(mesh_);
  }

  // Loads the map's parameters and every tile of it.
  bool load(const fs::path& dir, uint32_t map_id, std::string& error) {
    char name[32];
    std::snprintf(name, sizeof(name), "%03u.mmap", map_id);
    FILE* f = std::fopen((dir / name).c_str(), "rb");
    if (!f) {
      error = "no navigation mesh for this map";
      return false;
    }
    dtNavMeshParams params;
    bool ok = std::fread(&params, sizeof(params), 1, f) == 1;
    std::fclose(f);
    if (!ok) {
      error = "unreadable .mmap";
      return false;
    }
    mesh_ = dtAllocNavMesh();
    if (dtStatusFailed(mesh_->init(&params))) {
      error = "navmesh init failed";
      return false;
    }

    char prefix[8];
    std::snprintf(prefix, sizeof(prefix), "%03u", map_id);
    for (const auto& entry : fs::directory_iterator(dir)) {
      const std::string file = entry.path().filename().string();
      if (file.size() != 14 || file.rfind(prefix, 0) != 0 || entry.path().extension() != ".mmtile") continue;
      if (add_tile(entry.path())) ++tiles_;
    }

    query_ = dtAllocNavMeshQuery();
    if (dtStatusFailed(query_->init(mesh_, kMaxNodes))) {
      error = "navmesh query init failed";
      return false;
    }
    outdoor_ = map_id == 0 || map_id == 1;
    filter_.setIncludeFlags(kNavGround | kNavWater);
    filter_.setExcludeFlags(kNavMagma | kNavSlime | kNavSteepSlopes);
    return true;
  }

  int tiles() const { return tiles_; }

  // Query the complete, filtered mesh, including cross-tile links. A small
  // polygon on a large surface is fine. Only reject a *whole* isolated patch.
  // Never remove polygons before projection: that can snap a point through a
  // wall or onto a different floor. This runs under the existing per-map lock.
  bool pocket(dtPolyRef seed) {
    if (!outdoor_) return false;
    auto known = pockets_.find(seed);
    if (known != pockets_.end()) return known->second;
    constexpr size_t max_polys = 64;
    constexpr float max_span = 48.f;
    std::vector<dtPolyRef> queue{seed};
    std::unordered_set<dtPolyRef> seen{seed};
    float lo_x = INFINITY, hi_x = -INFINITY, lo_y = INFINITY, hi_y = -INFINITY;
    bool isolated = true;
    for (size_t i = 0; i < queue.size(); ++i) {
      const dtMeshTile* tile;
      const dtPoly* poly;
      mesh_->getTileAndPolyByRefUnsafe(queue[i], &tile, &poly);
      for (int j = 0; j < poly->vertCount; ++j) {
        const auto v = from_detour(&tile->verts[3 * poly->verts[j]]);
        lo_x = std::min(lo_x, v.x);
        hi_x = std::max(hi_x, v.x);
        lo_y = std::min(lo_y, v.y);
        hi_y = std::max(hi_y, v.y);
      }
      if (hi_x - lo_x > max_span || hi_y - lo_y > max_span || queue.size() > max_polys) {
        isolated = false;
        break;
      }
      for (auto j = poly->firstLink; j != DT_NULL_LINK; j = tile->links[j].next) {
        const auto ref = tile->links[j].ref;
        if (ref && query_->isValidPolyRef(ref, &filter_) && seen.insert(ref).second)
          queue.push_back(ref);
      }
    }
    if (pockets_.size() >= 65536) pockets_.clear();
    pockets_[seed] = isolated;
    return isolated;
  }

  bool nearest(const Vec3& point, const float* extents, dtPolyRef* ref, Vec3* found) {
    float p[3], closest[3];
    to_detour(point, p);
    if (dtStatusFailed(query_->findNearestPoly(p, extents, &filter_, ref, closest)) || !*ref) return false;
    if (pocket(*ref)) return false;
    *found = from_detour(closest);
    return true;
  }

  json path(const Vec3& start, const Vec3& end, float step) {
    const float extents[3] = {5.0f, 10.0f, 5.0f};
    dtPolyRef start_ref = 0, end_ref = 0;
    Vec3 s, e;
    if (!nearest(start, extents, &start_ref, &s)) return {{"status", "no_path"}, {"reason", "start is off the mesh"}};
    if (!nearest(end, extents, &end_ref, &e)) return {{"status", "no_path"}, {"reason", "end is off the mesh"}};

    float sp[3], ep[3];
    to_detour(s, sp);
    to_detour(e, ep);
    std::vector<dtPolyRef> polys(kMaxPolys);
    int npolys = 0;
    dtStatus st = query_->findPath(start_ref, end_ref, sp, ep, &filter_, polys.data(), &npolys, kMaxPolys);
    if (dtStatusFailed(st) || npolys == 0) return {{"status", "no_path"}, {"reason", "no route"}};

    // If the route ends short of the goal, walk to the closest reachable point.
    bool partial = polys[npolys - 1] != end_ref;
    if (partial) {
      float clamped[3];
      bool over = false;
      if (dtStatusSucceed(query_->closestPointOnPoly(polys[npolys - 1], ep, clamped, &over))) dtVcopy(ep, clamped);
    }

    std::vector<float> corners(kMaxPolys * 3);
    int ncorners = 0;
    st = query_->findStraightPath(sp, ep, polys.data(), npolys, corners.data(), nullptr, nullptr, &ncorners,
                                  kMaxPolys);
    if (dtStatusFailed(st) || ncorners == 0) return {{"status", "no_path"}, {"reason", "straight path failed"}};

    // Between corners, add a point every `step` yards at the mesh's height, so the
    // route follows the ground instead of cutting through hills.
    json points = json::array();
    Vec3 prev = from_detour(&corners[0]);
    points.push_back(to_json(prev));
    float length = 0.0f;
    const float sample_extents[3] = {1.0f, 8.0f, 1.0f};
    for (int i = 1; i < ncorners; ++i) {
      Vec3 next = from_detour(&corners[i * 3]);
      float seg = distance(prev, next);
      int pieces = std::max(1, static_cast<int>(std::floor(seg / step)));
      for (int k = 1; k < pieces; ++k) {
        float t = static_cast<float>(k) / pieces;
        Vec3 mid{prev.x + (next.x - prev.x) * t, prev.y + (next.y - prev.y) * t, prev.z + (next.z - prev.z) * t};
        dtPolyRef ref = 0;
        Vec3 on_mesh;
        if (nearest(mid, sample_extents, &ref, &on_mesh)) mid.z = on_mesh.z;
        points.push_back(to_json(mid));
      }
      points.push_back(to_json(next));
      length += seg;
      prev = next;
    }
    return {{"status", partial ? "partial" : "complete"}, {"points", points}, {"length", length}};
  }

  std::mutex lock;

 private:
  bool add_tile(const fs::path& path) {
    FILE* f = std::fopen(path.c_str(), "rb");
    if (!f) return false;
    MmapTileHeader header;
    bool ok = std::fread(&header, sizeof(header), 1, f) == 1 && header.mmapMagic == kMmapMagic &&
              header.mmapVersion == kMmapVersion && header.dtVersion == DT_NAVMESH_VERSION;
    unsigned char* data = nullptr;
    if (ok) {
      data = static_cast<unsigned char*>(dtAlloc(header.size, DT_ALLOC_PERM));
      ok = data && std::fread(data, header.size, 1, f) == 1;
    }
    std::fclose(f);
    if (!ok) {
      if (data) dtFree(data);
      return false;
    }
    dtTileRef ref = 0;
    if (dtStatusFailed(mesh_->addTile(data, header.size, DT_TILE_FREE_DATA, 0, &ref))) {
      dtFree(data);
      return false;
    }
    return true;
  }

  dtNavMesh* mesh_ = nullptr;
  dtNavMeshQuery* query_ = nullptr;
  dtQueryFilter filter_;
  int tiles_ = 0;
  bool outdoor_ = false;
  std::unordered_map<dtPolyRef, bool> pockets_;
};

class Navigator {
 public:
  explicit Navigator(fs::path dir) : dir_(std::move(dir)) {}

  // Returns the loaded mesh for `map_id`, loading it on first use.
  MapMesh* mesh(uint32_t map_id, std::string& error) {
    std::lock_guard<std::mutex> guard(maps_lock_);
    auto it = maps_.find(map_id);
    if (it != maps_.end()) return it->second.get();
    auto mesh = std::make_unique<MapMesh>();
    if (!mesh->load(dir_ / "mmaps", map_id, error)) return nullptr;
    std::fprintf(stderr, "loaded map %u: %d tiles\n", map_id, mesh->tiles());
    return (maps_[map_id] = std::move(mesh)).get();
  }

  // The map's terrain; its grids load on first use (Terrain locks itself).
  Terrain& terrain(uint32_t map_id) {
    std::lock_guard<std::mutex> guard(maps_lock_);
    auto& t = terrains_[map_id];
    if (!t) t = std::make_unique<Terrain>(dir_, map_id);
    return *t;
  }

  json loaded() {
    std::lock_guard<std::mutex> guard(maps_lock_);
    json out = json::object();
    for (auto& [id, mesh] : maps_) out[std::to_string(id)] = mesh->tiles();
    return out;
  }

 private:
  fs::path dir_;
  std::mutex maps_lock_;
  std::map<uint32_t, std::unique_ptr<MapMesh>> maps_;
  std::map<uint32_t, std::unique_ptr<Terrain>> terrains_;
};

// Put each route point on the ground under it, as VMaNGOS does for creature paths
// (UpdateAllowedPositionZ). The mesh is a simplified surface that can sit well above
// the ground; the search starts from the mesh height, so it finds the floor the route
// is on, not one above or below it.
void ground_points(json& result, Terrain& terrain) {
  if (!result.contains("points")) return;
  for (auto& p : result["points"]) {
    float z = terrain.height(p[0].get<float>(), p[1].get<float>(), p[2].get<float>());
    if (z > INVALID_HEIGHT) p[2] = z;
  }
}

void reply(httplib::Response& res, int status, const json& body) {
  res.status = status;
  res.set_content(body.dump(), "application/json");
}

}  // namespace

int main(int argc, char** argv) {
  const char* dir_env = std::getenv("DATA_DIR");
  const char* port_env = std::getenv("PORT");
  std::string dir = dir_env ? dir_env : "/data";
  Navigator nav(dir);
  int port = port_env ? std::atoi(port_env) : 8090;

  httplib::Server server;

  server.Get("/health", [&](const httplib::Request&, httplib::Response& res) {
    reply(res, 200, {{"ok", true}, {"maps_loaded", nav.loaded()}});
  });

  auto with_map = [&](const httplib::Request& req, httplib::Response& res, auto&& fn) {
    try {
      json body = json::parse(req.body);
      uint32_t map_id = body.at("map").get<uint32_t>();
      std::string error;
      MapMesh* mesh = nav.mesh(map_id, error);
      if (!mesh) return reply(res, 404, {{"error", error}});
      std::lock_guard<std::mutex> guard(mesh->lock);  // a query object is not thread-safe
      reply(res, 200, fn(*mesh, body));
    } catch (const std::exception& e) {
      reply(res, 400, {{"error", e.what()}});
    }
  };

  server.Post("/path", [&](const httplib::Request& req, httplib::Response& res) {
    with_map(req, res, [&](MapMesh& mesh, const json& body) {
      float step = body.value("step", 2.0f);
      if (step < 0.5f) step = 0.5f;
      json result = mesh.path(vec_from(body.at("start")), vec_from(body.at("end")), step);
      ground_points(result, nav.terrain(body.at("map").get<uint32_t>()));
      return result;
    });
  });

  server.Post("/sight", [&](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const auto& targets = body.at("targets");
      if (!targets.is_array() || targets.size() > 512)
        return reply(res, 400, {{"error", "expected at most 512 targets"}});
      auto point = [](const json& row) {
        Vec3 p = vec_from(row);
        if (!(std::abs(p.x) <= 17100 && std::abs(p.y) <= 17100 && std::abs(p.z) <= 17100))
          throw std::invalid_argument("invalid sight coordinate");
        return p;
      };
      const auto eye = point(body.at("eye"));
      auto& terrain = nav.terrain(body.at("map").get<uint32_t>());
      auto results = json::array();
      for (const auto& target : targets) {
        const auto p = point(target);
        results.push_back(std::hypot(p.x-eye.x, p.y-eye.y, p.z-eye.z) <= 256 &&
                          terrain.clear(eye.x, eye.y, eye.z, p.x, p.y, p.z));
      }
      reply(res, 200, {{"clear", results}});
    } catch (const std::exception& e) {
      reply(res, 400, {{"error", e.what()}});
    }
  });

  server.Post("/height", [&](const httplib::Request& req, httplib::Response& res) {
    try {
      json body = json::parse(req.body);
      Vec3 p = vec_from(body.at("point"));
      float search = body.value("search", DEFAULT_HEIGHT_SEARCH);
      float z = nav.terrain(body.at("map").get<uint32_t>()).height(p.x, p.y, p.z, search);
      if (z <= INVALID_HEIGHT) return reply(res, 200, {{"found", false}});
      reply(res, 200, {{"found", true}, {"z", z}});
    } catch (const std::exception& e) {
      reply(res, 400, {{"error", e.what()}});
    }
  });

  server.Post("/nearest", [&](const httplib::Request& req, httplib::Response& res) {
    with_map(req, res, [](MapMesh& mesh, const json& body) {
      json search = body.value("search", json::array({5.0, 10.0, 5.0}));
      Vec3 s = vec_from(search);
      float extents[3] = {s.y, s.z, s.x};  // search box in Detour order
      dtPolyRef ref = 0;
      Vec3 found;
      if (!mesh.nearest(vec_from(body.at("point")), extents, &ref, &found)) return json{{"found", false}};
      return json{{"found", true}, {"point", to_json(found)}};
    });
  });

  std::fprintf(stderr, "navigation service on port %d, data from %s\n", port, dir.c_str());
  return server.listen("0.0.0.0", port) ? 0 : 1;
}
