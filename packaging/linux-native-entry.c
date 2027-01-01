/* SPDX-License-Identifier: GPL-3.0-or-later
 * SPDX-FileCopyrightText: 2026 OpenNAOE
 *
 * Start the compiled engine with this installation's isolated CPython runtime.
 * Cluster exports use the activated Python 3.12 environment on the user's PATH.
 */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *commands[] = {
    "gui", "cluster", "execution_results", "run_record", "run_case",
    "clean_case", "apply_solver_dicts", "mesh_gate", "post", "report", "wave_damping", "stage", "provision", "isolation"
};

int main(int argc, char **argv) {
    const char *module = NULL;
    for (size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i) {
        if (argc >= 2 && strcmp(argv[1], commands[i]) == 0)
            module = commands[i];
    }
    if (module && strcmp(module, "gui") == 0) module = "gui.__main__";
    if (module && strcmp(module, "stage") == 0) module = "runtime_install";
    if (module && strcmp(module, "provision") == 0) module = "runtime_setup";
    if (module && strcmp(module, "isolation") == 0) module = "wsl_policy";
    if (module == NULL) {
        fputs("Usage: hullcfd COMMAND [arguments]\nCommands:", stderr);
        for (size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i)
            fprintf(stderr, " %s", commands[i]);
        fputc('\n', stderr);
        return argc == 2 && strcmp(argv[1], "--help") == 0 ? 0 : 2;
    }

    char root[PATH_MAX], interpreter[PATH_MAX];
    ssize_t length = readlink("/proc/self/exe", root, sizeof(root));
    if (length <= 0 || (size_t)length >= sizeof(root)) {
        fputs("Cannot locate the installed CFD engine.\n", stderr);
        return 1;
    }
    root[length] = '\0';
    char *slash = strrchr(root, '/');
    if (slash == NULL) return 1;
    *slash = '\0';
    if (snprintf(interpreter, sizeof(interpreter), "%s/.venv/bin/python3.12", root)
            >= (int)sizeof(interpreter)) return 1;
    char *python = interpreter;
    if (access(interpreter, F_OK) < 0) {
        if (errno != ENOENT) { perror(interpreter); return 1; }
        python = "python3.12";
    }
    char **args = calloc((size_t)argc + 8, sizeof(*args));
    if (args == NULL) return 1;
    args[0] = python;
    args[1] = "-I";
    args[2] = "-B";
    args[3] = "-c";
    args[4] = "import importlib,sys; "
              "sys.version_info[:2]==(3,12) or sys.exit('HullCFD requires CPython 3.12'); "
              "sys.path.insert(0,sys.argv.pop(1)); name=sys.argv.pop(1); "
              "sys.argv[0]='hullcfd '+name.split('.')[0]; "
              "sys.exit(importlib.import_module('shipcfd.'+name).main())";
    args[5] = root;
    args[6] = (char *)module;
    for (int i = 2; i < argc; ++i) args[i+5] = argv[i];
    execvp(python, args);
    perror(python);
    free(args);
    return 1;
}
