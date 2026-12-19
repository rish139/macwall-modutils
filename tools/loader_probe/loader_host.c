/*
 * loader_host.c — tiny, deliberately dumb helper for tools/plugin_loadcheck.py (Lane G).
 *
 * It exists for two jobs only, both of them facts about this machine rather than about the game:
 *
 *   probe <flags-hex> <image>...
 *       dlopen() each image in the given order with the given dlopen flags, print one
 *       tab-separated record per image and stop at the first failure, printing dlerror()
 *       verbatim. Entry points are NEVER called: this process has no engine, so calling a
 *       plugin's Main()/Supports() would be meaningless. A crash in a static initializer is a
 *       property of this engine-less process, not evidence about the game.
 *
 *   check <libs-file> [<syms-file>]
 *       libs-file: lines "<name>\t<candidate>|<candidate>|..."
 *       dlopen() each library (first candidate that works), reporting which spec loaded and
 *       which failed. Then, if syms-file is given, dlsym(RTLD_DEFAULT, sym-with-one-leading-
 *       underscore-stripped) for every name in it, reporting FOUND/MISSING.
 *       This answers exactly one question: does the operating system provide this symbol?
 *       It never fakes or defines anything.
 *
 * Output: one tab-separated record per line on stdout, line-buffered (so the parent still sees
 * what happened if this process dies from a signal). Exit: 0 ok, 3 dlopen/dlerror failure,
 * 4 usage.
 */

#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void emit(const char *a, const char *b, const char *c, const char *d)
{
    printf("%s\t%s\t%s\t%s\n", a, b, c, d ? d : "-");
    fflush(stdout);
}

static char *trim(char *s)
{
    while (*s == ' ' || *s == '\t' || *s == '\r' || *s == '\n')
        s++;
    size_t n = strlen(s);
    while (n > 0 && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' ' || s[n - 1] == '\t'))
        s[--n] = '\0';
    return s;
}

static int do_probe(int argc, char **argv)
{
    if (argc < 1) {
        fprintf(stderr, "probe: needs <flags-hex> <image>...\n");
        return 4;
    }
    long flags = strtol(argv[0], NULL, 0);
    printf("# host=loader_probe mode=probe flags=0x%lx images=%d\n", flags, argc - 1);
    fflush(stdout);
    for (int i = 1; i < argc; i++) {
        void *h = dlopen(argv[i], (int)flags);
        if (!h) {
            const char *e = dlerror();
            emit("R", argv[i], "DLERROR", e ? e : "(dlerror returned NULL)");
            return 3;
        }
        char buf[64];
        snprintf(buf, sizeof buf, "handle=%p", h);
        emit("R", argv[i], "LOADED", buf);
    }
    emit("R", "-", "DONE", "all requested images loaded; no entry point called");
    return 0;
}

/* Split "a|b|c" and return the first candidate that dlopen()s. */
static int load_candidates(const char *name, char *specs)
{
    char *copy = strdup(specs);
    char *save = NULL;
    for (char *tok = strtok_r(copy, "|", &save); tok; tok = strtok_r(NULL, "|", &save)) {
        char *spec = trim(tok);
        if (!*spec)
            continue;
        void *h = dlopen(spec, RTLD_NOW | RTLD_GLOBAL);
        if (h) {
            emit("L", name, "OK", spec);
            free(copy);
            return 0;
        }
        const char *e = dlerror();
        emit("L", name, "FAIL", e ? e : spec);
    }
    free(copy);
    return -1;
}

static int do_check(int argc, char **argv)
{
    if (argc < 1) {
        fprintf(stderr, "check: needs <libs-file> [<syms-file>]\n");
        return 4;
    }
    FILE *lf = fopen(argv[0], "r");
    if (!lf) {
        fprintf(stderr, "check: cannot open %s\n", argv[0]);
        return 4;
    }
    char line[8192];
    int loaded = 0, failed = 0;
    while (fgets(line, sizeof line, lf)) {
        char *l = trim(line);
        if (!*l || *l == '#')
            continue;
        char *tab = strchr(l, '\t');
        if (!tab)
            continue;
        *tab = '\0';
        if (load_candidates(trim(l), tab + 1) == 0)
            loaded++;
        else
            failed++;
    }
    fclose(lf);
    printf("# host=loader_probe mode=check libs_loaded=%d libs_failed=%d\n", loaded, failed);
    fflush(stdout);

    if (argc < 2)
        return 0;

    FILE *sf = fopen(argv[1], "r");
    if (!sf) {
        fprintf(stderr, "check: cannot open %s\n", argv[1]);
        return 4;
    }
    int found = 0, missing = 0;
    while (fgets(line, sizeof line, sf)) {
        char *l = trim(line);
        if (!*l || *l == '#')
            continue;
        /* Mach-O symbol names carry one leading underscore that dlsym does not use. */
        const char *probe = (*l == '_') ? l + 1 : l;
        void *p = dlsym(RTLD_DEFAULT, probe);
        if (p) {
            char buf[64];
            snprintf(buf, sizeof buf, "addr=%p", p);
            emit("S", l, "FOUND", buf);
            found++;
        } else {
            emit("S", l, "MISSING", "-");
            missing++;
        }
    }
    fclose(sf);
    printf("# host=loader_probe syms_found=%d syms_missing=%d\n", found, missing);
    fflush(stdout);
    return 0;
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc < 2) {
        fprintf(stderr,
                "usage: %s probe <flags-hex> <image>...\n"
                "       %s check <libs-file> [<syms-file>]\n",
                argv[0], argv[0]);
        return 4;
    }
    if (strcmp(argv[1], "probe") == 0)
        return do_probe(argc - 2, argv + 2);
    if (strcmp(argv[1], "check") == 0)
        return do_check(argc - 2, argv + 2);
    fprintf(stderr, "%s: unknown mode '%s'\n", argv[0], argv[1]);
    return 4;
}
