// SPDX-License-Identifier: AGPL-3.0-only
/*
 * The gate's WebAssembly exports, around the two functions Gate/Wire.lean exports
 * (`suslik_gate_init`, the initial `Gate`, and `suslik_gate_step`, its `stepBytes`).
 *
 *   gate_init()               initializes the Lean module once, then the gate (as gate_reset)
 *   gate_alloc(len) -> ptr    a buffer for the next event's `len` bytes
 *   gate_step(ptr, len) -> p  runs the event in that buffer; `p` points to a u32 length
 *                             (little-endian) followed by that many output bytes, valid
 *                             until the next call
 *   gate_reset()              back to the initial gate: no state, no secrets
 *
 * The host writes the event into the buffer gate_alloc returned, then calls gate_step with
 * that pointer and length; anything else traps. There is one gate per module instance.
 *
 * A trap poisons the instance: every export sets `busy` on entry and clears it on return, and
 * traps on entry if it is still set. A trap in the middle of a step (out of memory on a huge
 * response, say) leaves the gate half-consumed; without this the next call would hand freed
 * memory back to Lean. After any trap the host must make a new instance.
 */
#include <lean/lean.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

lean_object *initialize_gate_Gate_Wire(uint8_t builtin);
void lean_initialize_runtime_module(void);
extern lean_object *suslik_gate_init;
lean_object *suslik_gate_step(lean_object *g, lean_object *input);

static int initialized;
static int busy;            /* inside an export; still set after a trap */
static lean_object *gate;   /* the current Gate, owned */
static lean_object *input;  /* the ByteArray gate_alloc handed out, owned until gate_step */
static uint8_t *output;     /* u32 length + bytes, from the last gate_step */

static void drop_buffers(void) {
    if (input != NULL) { lean_dec(input); input = NULL; }
    free(output);
    output = NULL;
}

static void enter(void) {
    if (busy) __builtin_trap();
    busy = 1;
}

static void leave(void) { busy = 0; }

static void reset_gate(void) {
    if (!initialized) __builtin_trap();
    drop_buffers();
    if (gate != NULL) lean_dec(gate);
    gate = suslik_gate_init;
    lean_inc(gate);
}

void gate_reset(void) {
    enter();
    reset_gate();
    leave();
}

void gate_init(void) {
    enter();
    if (!initialized) {
        lean_initialize_runtime_module();
        lean_object *r = initialize_gate_Gate_Wire(1);
        if (!lean_io_result_is_ok(r)) __builtin_trap();
        lean_dec(r);
        initialized = 1;
    }
    reset_gate();
    leave();
}

/* Events larger than this are refused: a list-of-bytes step over 8 MiB already takes seconds
   and hundreds of MiB, and the limit keeps the size arithmetic far from wrapping. */
#define MAX_EVENT (8u << 20)

uint8_t *gate_alloc(uint32_t len) {
    enter();
    if (!initialized || len > MAX_EVENT) __builtin_trap();
    drop_buffers();
    input = lean_alloc_sarray(1, len, len);
    uint8_t *p = lean_sarray_cptr(input);
    leave();
    return p;
}

uint8_t *gate_step(uint8_t *ptr, uint32_t len) {
    enter();
    if (!initialized || gate == NULL || input == NULL || ptr != lean_sarray_cptr(input)
        || len != lean_sarray_size(input)) {
        __builtin_trap();
    }
    lean_object *in = input;
    lean_object *g = gate;
    input = NULL;
    gate = NULL; /* consumed by the step; nothing may see it if the step traps */
    lean_object *r = suslik_gate_step(g, in); /* consumes g and in */
    gate = lean_ctor_get(r, 0);
    lean_object *out = lean_ctor_get(r, 1);
    lean_inc(gate);
    lean_inc(out);
    lean_dec(r);

    size_t n = lean_sarray_size(out);
    if (n > UINT32_MAX - 4) __builtin_trap();
    free(output);
    output = (uint8_t *)malloc(4 + n);
    if (output == NULL) __builtin_trap();
    output[0] = (uint8_t)n;
    output[1] = (uint8_t)(n >> 8);
    output[2] = (uint8_t)(n >> 16);
    output[3] = (uint8_t)(n >> 24);
    memcpy(output + 4, lean_sarray_cptr(out), n);
    lean_dec(out);
    leave();
    return output;
}
