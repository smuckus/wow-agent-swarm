// Stand-in for VMaNGOS's Log.h, so its collision-model library (src/game/vmap) builds
// outside the server. The library only writes diagnostics through these names; the
// navigation service has no use for them, so they are discarded.
#ifndef WOWSWARM_SHIM_LOG_H
#define WOWSWARM_SHIM_LOG_H

enum LogType { LOG_BASIC };
enum LogLevel { LOG_LVL_MINIMAL, LOG_LVL_BASIC, LOG_LVL_DETAIL, LOG_LVL_DEBUG, LOG_LVL_ERROR };

struct WowswarmNullLog
{
    template <typename... Args>
    void Out(Args&&...) const {}
};
static WowswarmNullLog const sLog;

#define LOG_FILTER_MAP_LOADING true
#define DEBUG_FILTER_LOG(F, ...) do {} while (0)

#endif
