/* libFuzzer target: any input is dropped, or decodes to a datagram that encodes back to the same
 * bytes. A datagram that is taken also gives one answer from rf_dgram_take. */
#include "rulfo.h"

#include <stdlib.h>
#include <string.h>

#define REQUIRE(condition) \
    do {                   \
        if (!(condition)) { \
            abort();       \
        }                  \
    } while (0)

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size);

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    rf_dgram datagram;
    if (rf_dgram_decode(data, size, &datagram) != RF_OK) {
        return 0;
    }
    REQUIRE(size >= RF_DGRAM_PREFACE_SIZE + RF_HEADER_SIZE && size <= RF_DGRAM_MAX_SIZE);
    REQUIRE(datagram.epoch != 0);
    if (datagram.kind == RF_WATCH) {
        REQUIRE(datagram.key.len > 0 && datagram.key.ptr == data + 48);
    } else if (datagram.kind == RF_VALUE) {
        REQUIRE(datagram.key.len == 0);
        REQUIRE(datagram.body.len == 0 || datagram.body.ptr == data + 48);
        rf_version have = {datagram.epoch, datagram.count};
        /* The same version is never new, and it is current only when marked so. */
        rf_take again = rf_dgram_take(have, datagram.epoch, &datagram);
        REQUIRE(again != RF_TAKE_NEW);
        REQUIRE((again == RF_TAKE_CURRENT) == (datagram.flags == RF_VALUE_CURRENT));
        REQUIRE((again == RF_TAKE_REFUSED) == (datagram.flags == RF_VALUE_REFUSED));
        /* A start below the newest one read is always dropped. */
        REQUIRE(rf_dgram_take((rf_version){0, 0}, datagram.epoch + 1, &datagram) == RF_TAKE_DROP ||
                datagram.epoch == UINT64_MAX);
    } else {
        REQUIRE(datagram.kind == RF_UNWATCH);
    }

    uint8_t out[RF_DGRAM_MAX_SIZE];
    size_t written = 0;
    REQUIRE(rf_dgram_encode(&datagram, out, sizeof out, &written) == RF_OK);
    REQUIRE(written == size);
    REQUIRE(memcmp(out, data, size) == 0);
    return 0;
}
