/* Not public: shared by frame.c and dgram.c. */
#ifndef RULFO_FRAME_INTERNAL_H
#define RULFO_FRAME_INTERNAL_H

#include <stdbool.h>

#include "rulfo.h"

/* Every integer on the wire is little-endian, on every host. */
uint64_t rf_load_le(const uint8_t *in, size_t width);
void rf_store_le(uint8_t *out, uint64_t value, size_t width);

/* RFC 3629: no overlong form, no surrogate, no code point above U+10FFFF. */
bool rf_is_utf8(const uint8_t *s, size_t len);

/* Reads the 32 bytes of a header with no rule applied but one: RF_ERR_KEY_LENGTH when the key is
 * longer than `length`. The caller checks `length`, the kind, the flags and the key. */
rf_status rf_header_read(const uint8_t in[RF_HEADER_SIZE], rf_header *header);


/* Writes the 32 bytes of `header` with no rule applied. The caller checked that the key is at
 * most 65535 bytes and that the key and body fit in 32 bits. */
void rf_header_write(const rf_header *header, uint8_t out[RF_HEADER_SIZE]);

#endif
