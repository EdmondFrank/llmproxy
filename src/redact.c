#define PCRE2_CODE_UNIT_WIDTH 8
#include <pcre2.h>
#include <pthread.h>
#include <string.h>
#include <stdint.h>

// Fixed, bounded patterns only. Never compile user-provided regexes on the I/O loop.
static const char patterns[] =
    "(?i)(?:"
    "(\\b(?:bearer\\s+|(?:api[_-]?key|access[_-]?key|secret[_-]?key|client[_-]?secret|password|token)[\\\"']?\\s*[:=]\\s*[\\\"']?)[^\\s\\\"',;]+|\\b(?:sk-|gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{10,})"
    "|([A-Z0-9._%+-]{1,64}@[A-Z0-9-]{1,63}(?:\\.[A-Z0-9-]{1,63}){1,12})"
    "|(https?://(?:[^/\\s]+@|[^\\s]*[?&][^\\s&=]*(?:token|password|signature|key|secret|auth)[^\\s&=]*=)[^\\s]*)"
    "|((?<![0-9])[0-9]{3}-[0-9]{2}-[0-9]{4}(?![0-9])|\\b(?:passport|national id|id card|ssn)\\s*[:=]\\s*[A-Z0-9-]{5,24})"
    "|((?<![A-Z0-9])(?:[0-9](?:-| (?![0-9]{3}-[0-9]{2}-[0-9]{4}))?){12,18}[0-9](?![A-Z0-9]))"
    "|((?<![A-Z0-9])\\+?(?:\\([0-9]{2,5}\\)[ .-]?)?(?:[0-9](?:[.-]| (?![0-9]{3}-[0-9]{2}-[0-9]{4}|[0-9]{4}[ -][0-9]{4}[ -]))?){9,14}[0-9](?![A-Z0-9]))"
    ")";
static pcre2_code *code;
static pthread_once_t once = PTHREAD_ONCE_INIT;
static void compile_patterns(void) {
    int err;
    PCRE2_SIZE offset;
    code = pcre2_compile((PCRE2_SPTR)patterns, PCRE2_ZERO_TERMINATED, 0, &err, &offset, NULL);
}

// Return 0 for no match, -1 for failure. The caller must never send unredacted
// text on failure. A match points into the original input, not a copied secret.
int find_pii(const unsigned char *data, size_t len, size_t offset, size_t *begin, size_t *end) {
    pthread_once(&once, compile_patterns);
    if (!code) return -1;
    pcre2_match_data *match = pcre2_match_data_create_from_pattern(code, NULL);
    if (!match) return -1;
    int rc = pcre2_match(code, data, len, offset, 0, match, NULL);
    if (rc > 1) {
        PCRE2_SIZE *ranges = pcre2_get_ovector_pointer(match);
        *begin = ranges[0];
        *end = ranges[1];
    }
    pcre2_match_data_free(match);
    return rc == PCRE2_ERROR_NOMATCH ? 0 : rc > 1 ? rc - 1 : -1;
}
