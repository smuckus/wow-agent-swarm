// Stand-in for VMaNGOS's src/shared/Errors.cpp, whose assertion handler needs a stack
// trace library. The vmap library reaches it only through MANGOS_ASSERT.
#include <cstdio>
#include <stdexcept>
#include "Errors.h"

void MaNGOS::Errors::PrintStacktraceAndThrow(char const* filename, int line, char const* functionName,
                                             char const* failedExpression, char const* message)
{
    std::fprintf(stderr, "%s:%d in %s: assertion failed: %s %s\n", filename, line, functionName,
                 failedExpression, message ? message : "");
    throw std::runtime_error("VMaNGOS assertion failed");
}
