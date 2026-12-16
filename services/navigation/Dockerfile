# Navigation service (see src/main.cpp). Builds against VMaNGOS's own code at the
# commit the server images were built from, so it reads the extracted data exactly
# as the server does:
# - Detour (dep/recastnavigation, VMaNGOS's patched copy; zlib license),
# - the collision model library (src/game/vmap) and G3D (dep/g3dlite), and
# - the terrain heightmap reader (GridMap, cut out of src/game/Maps by
#   extract_gridmap.sh).
# This service is therefore GPLv2, like VMaNGOS (LICENSE in this folder).

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
      g++ make git ca-certificates curl zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

ARG VMANGOS_COMMIT=89a0aefe4dcf3d2de292bdff3b90391aaab3ecea
ARG HTTPLIB_VERSION=v0.70.0
ARG JSON_VERSION=v3.12.0

WORKDIR /src
RUN git init -q vmangos && cd vmangos \
    && git remote add origin https://github.com/vmangos/core.git \
    && git sparse-checkout set --no-cone \
         /LICENSE /dep/recastnavigation/Detour/ /dep/recastnavigation/License.txt \
         /dep/g3dlite/ /src/game/vmap/ /src/framework/ /src/shared/ \
         /src/game/Maps/GridMap.h /src/game/Maps/GridMap.cpp \
         /src/game/Maps/GridMapDefines.h /src/game/Maps/GridDefines.h \
    && git fetch -q --depth 1 --filter=blob:none origin "$VMANGOS_COMMIT" \
    && git checkout -q FETCH_HEAD
RUN mkdir -p include/nlohmann \
    && curl -fsSL -o include/httplib.h \
       "https://raw.githubusercontent.com/yhirose/cpp-httplib/${HTTPLIB_VERSION}/httplib.h" \
    && curl -fsSL -o include/nlohmann/json.hpp \
       "https://raw.githubusercontent.com/nlohmann/json/${JSON_VERSION}/single_include/nlohmann/json.hpp"

COPY extract_gridmap.sh ./
COPY shim/ ./shim/
COPY src/ ./app/
RUN mkdir gen && sh extract_gridmap.sh vmangos gen
# `-include mutex`: VMaNGOS's vmap sources get <mutex> through server headers.
RUN V=vmangos \
    && G3D_SOURCES=$(sed -n '/add_library(g3dlite/,/)/p' $V/dep/g3dlite/CMakeLists.txt \
         | grep -o 'source/[A-Za-z0-9_]*\.cpp' | sed "s|^|$V/dep/g3dlite/|") \
    && g++ -std=c++17 -O2 -w -pthread -include mutex \
      -I include -I gen -I shim -I app \
      -I $V/src -I $V/src/framework -I $V/src/shared -I $V/src/game -I $V/src/game/vmap \
      -I $V/dep/g3dlite/include -I $V/dep/recastnavigation/Detour/Include \
      app/main.cpp gen/gridmap_vmangos.cpp shim/errors.cpp \
      $V/dep/recastnavigation/Detour/Source/*.cpp \
      $V/src/game/vmap/BIH.cpp $V/src/game/vmap/VMapManager2.cpp $V/src/game/vmap/MapTree.cpp \
      $V/src/game/vmap/WorldModel.cpp $V/src/game/vmap/ModelInstance.cpp \
      $V/src/game/vmap/TileAssembler.cpp \
      $G3D_SOURCES \
      -lz -o /navigation

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /navigation /usr/local/bin/navigation
COPY LICENSE /usr/share/doc/navigation/LICENSE
COPY --from=build /src/vmangos/dep/recastnavigation/License.txt /usr/share/doc/navigation/Detour-License.txt
USER 1000:1000
ENV DATA_DIR=/data PORT=8090
EXPOSE 8090
ENTRYPOINT ["/usr/local/bin/navigation"]
