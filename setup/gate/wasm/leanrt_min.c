// SPDX-License-Identifier: AGPL-3.0-only
/*
 * The minimal Lean runtime the gate's WebAssembly module links against.
 *
 * The gate is written in a subset of Lean (see ../README.md) whose generated C calls only
 * `lean.h` primitives. Most are inline in `lean.h`; this file defines the out-of-line ones the
 * gate's C references, and nothing else, so the module needs no imports:
 *
 *   - allocation through wasi-libc's `malloc`/`free` (no `memory.grow` beyond what malloc does);
 *   - the cold path of reference counting: freeing an object graph, iteratively, and marking
 *     closed terms persistent;
 *   - closure application (`lean_apply_*`), for `Secrets`, which is a function;
 *   - closed terms computed once, on first use (`lean_obj_once_cold`);
 *   - `List`/`Array`/`ByteArray` conversions used at the gate's byte boundary;
 *   - no-op initializers for the runtime, `Init` and the compile-time-only `GateSyntax`;
 *   - traps for what the gate never does: panics, big (> 2^31 - 1) natural numbers, threads.
 *
 * Objects are single-threaded (`m_rc > 0`) or persistent (`m_rc == 0`); a multi-threaded or
 * sticky count is never created here and traps if seen. Only wasm32 is supported.
 */
#include <lean/lean.h>
#include <stdlib.h>
#include <string.h>

LEAN_CASSERT(sizeof(void *) == 4);

#define TRAP() __builtin_trap()

/* ---- Allocation --------------------------------------------------------------------------- */

static void *xmalloc(size_t sz) {
    void *p = malloc(sz);
    if (p == NULL) TRAP();
    return p;
}

lean_object *lean_alloc_small_object_core(unsigned sz) {
    lean_object *o = (lean_object *)xmalloc(sz);
    o->m_cs_sz = (unsigned short)sz;
    return o;
}

void *mi_malloc(size_t sz) { return xmalloc(sz); }
void mi_free(void *p) { free(p); }

lean_object *lean_alloc_object(size_t sz) {
    lean_object *o = (lean_object *)xmalloc(sz);
    o->m_cs_sz = 0;
    return o;
}

void lean_free_object(lean_object *o) { free(o); }

void lean_inc_heartbeat(void) {}

/* ---- Errors ------------------------------------------------------------------------------- */

LEAN_NORETURN void lean_internal_panic(char const *msg) { (void)msg; TRAP(); }
LEAN_NORETURN void lean_internal_panic_out_of_memory(void) { TRAP(); }
LEAN_NORETURN void lean_internal_panic_unreachable(void) { TRAP(); }
LEAN_NORETURN void lean_internal_panic_rc_overflow(void) { TRAP(); }
LEAN_NORETURN void lean_internal_panic_overflow(void) { TRAP(); }

lean_object *lean_panic_fn(lean_object *default_val, lean_object *msg) {
    (void)default_val; (void)msg;
    TRAP();
}

/* ---- Freeing ------------------------------------------------------------------------------ */

/* A growable stack of objects, for walking object graphs without recursion (a list of a few
   thousand bytes would otherwise nest that deep). */
typedef struct {
    lean_object **items;
    size_t size, cap;
} stack;

static void stack_push(stack *s, lean_object *o) {
    if (s->size == s->cap) {
        size_t cap = s->cap ? 2 * s->cap : 64;
        lean_object **items = (lean_object **)realloc(s->items, cap * sizeof(lean_object *));
        if (items == NULL) TRAP();
        s->items = items;
        s->cap = cap;
    }
    s->items[s->size++] = o;
}

/* Calls `f` on each object field of `o`. */
static void each_child(lean_object *o, void (*f)(stack *, lean_object *), stack *s) {
    uint8_t tag = lean_ptr_tag(o);
    if (tag <= LeanMaxCtorTag) {
        unsigned n = lean_ctor_num_objs(o);
        for (unsigned i = 0; i < n; i++) f(s, lean_ctor_get(o, i));
    } else if (tag == LeanClosure) {
        unsigned n = lean_closure_num_fixed(o);
        for (unsigned i = 0; i < n; i++) f(s, lean_closure_get(o, i));
    } else if (tag == LeanArray) {
        size_t n = lean_array_size(o);
        for (size_t i = 0; i < n; i++) f(s, lean_array_get_core(o, i));
    } else if (tag == LeanScalarArray || tag == LeanString) {
        /* no object fields */
    } else {
        TRAP(); /* thunks, tasks, refs, external and big-number objects: never made here */
    }
}

/* Drops one reference to a child; a child that reaches zero joins the stack to be freed. */
static void drop_child(stack *s, lean_object *o) {
    if (lean_is_scalar(o)) return;
    int rc = o->m_rc;
    if (rc > 1) o->m_rc = rc - 1;
    else if (rc == 1) stack_push(s, o);
    else if (rc < 0) TRAP();
    /* rc == 0: persistent */
}

void lean_dec_ref_cold(lean_object *o) {
    if (o->m_rc != 1) TRAP();
    stack s = {0};
    stack_push(&s, o);
    while (s.size) {
        lean_object *x = s.items[--s.size];
        each_child(x, drop_child, &s);
        free(x);
    }
    free(s.items);
}

void lean_inc_ref_huge_n(lean_object *o, size_t n) {
    (void)o; (void)n;
    TRAP();
}

/* Closed terms live as long as the module: their graph gets count 0, which `lean_inc` and
   `lean_dec` leave alone. */
static void mark_child(stack *s, lean_object *o) {
    if (lean_is_scalar(o) || o->m_rc == 0) return;
    o->m_rc = 0;
    stack_push(s, o);
}

void lean_mark_persistent(lean_object *o) {
    stack s = {0};
    mark_child(&s, o);
    while (s.size) each_child(s.items[--s.size], mark_child, &s);
    free(s.items);
}

void lean_mark_mt(lean_object *o) { (void)o; TRAP(); }

/* ---- Natural numbers ------------------------------------------------------------------------ */

/* The gate's `Nat`s are small (below 2^31 on wasm32: lengths, depths, counts); these are the
   paths for big ones, which it never makes. */
lean_object *lean_nat_big_add(lean_object *a, lean_object *b) { (void)a; (void)b; TRAP(); }
lean_object *lean_nat_big_sub(lean_object *a, lean_object *b) { (void)a; (void)b; TRAP(); }
bool lean_nat_big_eq(lean_object *a, lean_object *b) { (void)a; (void)b; TRAP(); }
bool lean_nat_big_le(lean_object *a, lean_object *b) { (void)a; (void)b; TRAP(); }
bool lean_nat_big_lt(lean_object *a, lean_object *b) { (void)a; (void)b; TRAP(); }
lean_obj_res lean_big_usize_to_nat(size_t n) { (void)n; TRAP(); }

/* ---- Closed terms ------------------------------------------------------------------------- */

/* A closed term computed on first use, then kept for the module's life (persistent).
   Single-threaded: a term whose computation needs itself traps. */
lean_object *lean_obj_once_cold(lean_object **loc, lean_once_cell_t *tok, lean_object *(*init)(void)) {
    if (tok->state == 2) TRAP();
    if (tok->state != 1) {
        tok->state = 2;
        lean_object *v = init();
        lean_mark_persistent(v);
        *loc = v;
        tok->state = 1;
    }
    return *loc;
}

/* ---- Closures ----------------------------------------------------------------------------- */

typedef lean_object *O;

/* Calls `fn`, which takes `arity` boxed arguments (an array of them above
   LEAN_CLOSURE_MAX_ARGS). */
static O call_fn(void *fn, unsigned arity, O *a) {
    switch (arity) {
    case 1: return ((O (*)(O))fn)(a[0]);
    case 2: return ((O (*)(O, O))fn)(a[0], a[1]);
    case 3: return ((O (*)(O, O, O))fn)(a[0], a[1], a[2]);
    case 4: return ((O (*)(O, O, O, O))fn)(a[0], a[1], a[2], a[3]);
    case 5: return ((O (*)(O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4]);
    case 6: return ((O (*)(O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5]);
    case 7: return ((O (*)(O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6]);
    case 8: return ((O (*)(O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7]);
    case 9: return ((O (*)(O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8]);
    case 10: return ((O (*)(O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9]);
    case 11: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10]);
    case 12: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11]);
    case 13: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12]);
    case 14: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12], a[13]);
    case 15: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12], a[13], a[14]);
    case 16: return ((O (*)(O, O, O, O, O, O, O, O, O, O, O, O, O, O, O, O))fn)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12], a[13], a[14], a[15]);
    default: return ((O (*)(O *))fn)(a);
    }
}

/* Applies closure `f` to `n` arguments, consuming `f` and the arguments. */
lean_obj_res lean_apply_m(lean_obj_arg f, unsigned n, lean_obj_arg *args) {
    while (1) {
        if (lean_ptr_tag(f) != LeanClosure) TRAP();
        unsigned arity = lean_closure_arity(f);
        unsigned fixed = lean_closure_num_fixed(f);
        if (fixed + n < arity) {
            /* Not saturated: a new closure with the extra arguments fixed. */
            O g = lean_alloc_closure(lean_closure_fun(f), arity, fixed + n);
            for (unsigned i = 0; i < fixed; i++) {
                O x = lean_closure_get(f, i);
                lean_inc(x);
                lean_closure_set(g, i, x);
            }
            for (unsigned i = 0; i < n; i++) lean_closure_set(g, fixed + i, args[i]);
            lean_dec(f);
            return g;
        }
        unsigned take = arity - fixed;
        O *all = (O *)xmalloc(arity * sizeof(O));
        for (unsigned i = 0; i < fixed; i++) {
            all[i] = lean_closure_get(f, i);
            lean_inc(all[i]);
        }
        for (unsigned i = 0; i < take; i++) all[fixed + i] = args[i];
        void *fn = lean_closure_fun(f);
        lean_dec(f);
        O r = call_fn(fn, arity, all);
        free(all);
        if (take == n) return r;
        /* Over-applied: the result is a closure taking the rest. */
        f = r;
        args += take;
        n -= take;
    }
}

lean_obj_res lean_apply_n(lean_obj_arg f, unsigned n, lean_obj_arg *args) { return lean_apply_m(f, n, args); }

lean_obj_res lean_apply_1(O f, O a1) { O a[] = {a1}; return lean_apply_m(f, 1, a); }
lean_obj_res lean_apply_2(O f, O a1, O a2) { O a[] = {a1, a2}; return lean_apply_m(f, 2, a); }
lean_obj_res lean_apply_3(O f, O a1, O a2, O a3) { O a[] = {a1, a2, a3}; return lean_apply_m(f, 3, a); }
lean_obj_res lean_apply_4(O f, O a1, O a2, O a3, O a4) { O a[] = {a1, a2, a3, a4}; return lean_apply_m(f, 4, a); }
/* 5 and 6 only for the case splitters Lean compiles alongside matches; the gate never calls them. */
lean_obj_res lean_apply_5(O f, O a1, O a2, O a3, O a4, O a5) {
    O a[] = {a1, a2, a3, a4, a5};
    return lean_apply_m(f, 5, a);
}
lean_obj_res lean_apply_6(O f, O a1, O a2, O a3, O a4, O a5, O a6) {
    O a[] = {a1, a2, a3, a4, a5, a6};
    return lean_apply_m(f, 6, a);
}

/* ---- Lists, arrays and byte arrays --------------------------------------------------------- */

/* `Array.mk`: a list's elements as an array. */
lean_obj_res lean_array_mk(lean_obj_arg lst) {
    size_t n = 0;
    for (O l = lst; !lean_is_scalar(l); l = lean_ctor_get(l, 1)) n++;
    O arr = lean_alloc_array(n, n);
    size_t i = 0;
    for (O l = lst; !lean_is_scalar(l); l = lean_ctor_get(l, 1)) {
        O x = lean_ctor_get(l, 0);
        lean_inc(x);
        lean_array_set_core(arr, i++, x);
    }
    lean_dec(lst);
    return arr;
}

/* `Array.toList`. */
lean_obj_res lean_array_to_list(lean_obj_arg arr) {
    O lst = lean_box(0);
    for (size_t i = lean_array_size(arr); i > 0; i--) {
        O x = lean_array_get_core(arr, i - 1);
        lean_inc(x);
        O c = lean_alloc_ctor(1, 2, 0);
        lean_ctor_set(c, 0, x);
        lean_ctor_set(c, 1, lst);
        lst = c;
    }
    lean_dec(arr);
    return lst;
}

/* `ByteArray.mk`: an array of boxed bytes as a byte array. */
lean_obj_res lean_byte_array_mk(lean_obj_arg arr) {
    size_t n = lean_array_size(arr);
    O b = lean_alloc_sarray(1, n, n);
    uint8_t *p = lean_sarray_cptr(b);
    for (size_t i = 0; i < n; i++) p[i] = (uint8_t)lean_unbox(lean_array_get_core(arr, i));
    lean_dec(arr);
    return b;
}

/* `ByteArray.data`: the bytes, boxed, as an array. */
lean_obj_res lean_byte_array_data(lean_obj_arg b) {
    size_t n = lean_sarray_size(b);
    O arr = lean_alloc_array(n, n);
    uint8_t *p = lean_sarray_cptr(b);
    for (size_t i = 0; i < n; i++) lean_array_set_core(arr, i, lean_box(p[i]));
    lean_dec(b);
    return arr;
}

/* ---- Module initialization ---------------------------------------------------------------- */

void lean_initialize_runtime_module(void) {}
void lean_initialize(void) {}

lean_object *initialize_Init(uint8_t builtin) {
    (void)builtin;
    return lean_io_result_mk_ok(lean_box(0));
}

/* The `b!"…"` elaborator: compile time only, nothing to run. */
lean_object *initialize_gate_GateSyntax(uint8_t builtin) {
    (void)builtin;
    return lean_io_result_mk_ok(lean_box(0));
}
