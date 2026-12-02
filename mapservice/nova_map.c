/* In-process MapLibre EGL 3D view for the Qt nav panel. The worker, 3D extruded buildings,
   POI labels, maneuver arrows, traffic-colored route, and overlay layers use the DriveOS C modules.
   The car is not a map layer: each frame carries the car's pixel, and the DriveOS puck is stamped there. */
#include "map/maneuver_arrow.h"
#include "map/map_engine.h"
#include "map/map_puck.h"
#include "map/map_style.h"
#include "map/map_worker.h"

#include <math.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define STYLE_NIGHT "mapbox://styles/mapbox/navigation-night-v1"
#define STYLE_FREE "https://tiles.openfreemap.org/styles/dark"
#define EMPTY "{\"type\":\"FeatureCollection\",\"features\":[]}"
#define MAN_ARROW_PX 56

static _Atomic bool s_free_style;
static _Atomic bool s_3d_buildings = true;
static _Atomic bool s_dense_pois = true;
static _Atomic int s_3d_minzoom_x100 = 1500;
static uint8_t s_arrow_px[MAN_ARROW_PX * MAN_ARROW_PX * 4];
static int s_arrow_ready;

typedef struct {
    char style[160];
    char token[512];
    char cache[512];
    dos_mapw_t *worker;
    uint8_t *clean;    /* the frame without a puck, so a later car move can be restamped */
    uint8_t *shown;
    size_t cap;
    uint32_t fw, fh, stride, tag_seq;
} nova_map_t;

static uint8_t s_puck[MAP_PUCK_PX * MAP_PUCK_PX * 4];
static int s_puck_ready;

static void puck_art(void)
{
    int i;
    if (s_puck_ready) return;
    map_puck_render(s_puck, MAP_PUCK_PX);   /* premultiplied RGBA; the frame is straight BGRA */
    for (i = 0; i < MAP_PUCK_PX * MAP_PUCK_PX; i++) {
        uint8_t *p = s_puck + i * 4, r = p[0], g = p[1], b = p[2], a = p[3];
        p[0] = a ? (uint8_t)(b * 255 / a) : 0;
        p[1] = a ? (uint8_t)(g * 255 / a) : 0;
        p[2] = a ? (uint8_t)(r * 255 / a) : 0;
    }
    s_puck_ready = 1;
}

static void sample_puck(float x, float y, uint8_t out[4])
{
    int x0, y0, i;
    float fx, fy;
    const uint8_t *p00, *p10, *p01, *p11;
    if (x < 0.f || y < 0.f || x >= MAP_PUCK_PX - 1 || y >= MAP_PUCK_PX - 1) {
        out[0] = out[1] = out[2] = out[3] = 0;
        return;
    }
    x0 = (int)x;
    y0 = (int)y;
    fx = x - x0;
    fy = y - y0;
    p00 = s_puck + (y0 * MAP_PUCK_PX + x0) * 4;
    p10 = p00 + 4;
    p01 = p00 + MAP_PUCK_PX * 4;
    p11 = p01 + 4;
    for (i = 0; i < 4; i++) {
        float v = p00[i] * (1.f - fx) * (1.f - fy) + p10[i] * fx * (1.f - fy)
                + p01[i] * (1.f - fx) * fy + p11[i] * fx * fy;
        out[i] = (uint8_t)(v + 0.5f);
    }
}

/* rot_deg is clockwise from the frame's up, the same angle DriveOS gives LVGL. */
static void stamp_puck(uint8_t *dst, uint32_t w, uint32_t h, uint32_t stride,
                       float cx, float cy, float rot_deg)
{
    float rad = rot_deg * (float)(M_PI / 180.0), cs = cosf(rad), sn = sinf(rad), half = MAP_PUCK_PX / 2.f;
    int x0 = (int)floorf(cx - half - 1.f), y0 = (int)floorf(cy - half - 1.f);
    int x1 = (int)ceilf(cx + half + 1.f), y1 = (int)ceilf(cy + half + 1.f);
    int x, y;
    puck_art();
    for (y = y0; y <= y1; y++) {
        if (y < 0 || y >= (int)h) continue;
        for (x = x0; x <= x1; x++) {
            float dx, dy, sx, sy;
            uint8_t s[4], *d;
            unsigned a, inv;
            if (x < 0 || x >= (int)w) continue;
            dx = (x + 0.5f) - cx;
            dy = (y + 0.5f) - cy;
            sx = dx * cs + dy * sn + half;
            sy = -dx * sn + dy * cs + half;
            sample_puck(sx, sy, s);
            if (!s[3]) continue;
            d = dst + (size_t)y * stride + (size_t)x * 4;
            a = s[3];
            inv = 255 - a;
            d[0] = (uint8_t)((s[0] * a + d[0] * inv + 127) / 255);
            d[1] = (uint8_t)((s[1] * a + d[1] * inv + 127) / 255);
            d[2] = (uint8_t)((s[2] * a + d[2] * inv + 127) / 255);
            d[3] = 255;
        }
    }
}

static int grow(uint8_t **buf, size_t *cap, size_t need)
{
    uint8_t *p;
    if (*buf && *cap >= need) return 1;
    p = realloc(*buf, need);
    if (!p) return 0;
    *buf = p;
    if (need > *cap) *cap = need;
    return 1;
}

static void add_layers(dos_map_t *m)
{
    const char *tp = getenv("DOS_MAP_TRAFFIC_TILES");
    const char *font = atomic_load(&s_free_style) ? "\"Noto Sans Regular\"" : "\"DIN Pro Medium\",\"Arial Unicode MS Regular\"";
    char b[2304];
    char first_label[160];

    /* The night style requests live-traffic tiles. On the Pi those downloads arrive
       truncated ("gzip decompression failed") while the streets tiles are fine.
       DriveOS drops the two sources; route colour comes from Directions. */
    if (!(tp && *tp && !strcmp(tp, "0"))) {
        static const char *const live[] = {"mapbox-traffic", "mapbox-incidents"};
        dos_map_drop_sources(m, live, 2);
    }

    if (!atomic_load(&s_free_style)) {
        if (atomic_load(&s_dense_pois) && dos_map_layer_exists(m, "poi-label") && dos_style_poi_filter_json(b, sizeof b))
            dos_map_set_filter(m, "poi-label", b);
        if (atomic_load(&s_dense_pois) && dos_map_layer_exists(m, "settlement-subdivision-label"))
            dos_map_set_layer_max_zoom(m, "settlement-subdivision-label", 19);
        if (atomic_load(&s_3d_buildings) && dos_map_layer_exists(m, "building") &&
            dos_map_first_layer_of_type(m, "symbol", first_label, sizeof first_label) &&
            dos_style_buildings_json(b, sizeof b, true, atomic_load(&s_3d_minzoom_x100) / 100.0) &&
            dos_map_add_layer_json_before(m, b, first_label)) {
            dos_map_set_layer_property(m, "building", "visibility", "\"none\"");
            if (dos_map_layer_exists(m, "building-outline"))
                dos_map_set_layer_property(m, "building-outline", "visibility", "\"none\"");
        }
    }

    dos_map_set_geojson(m, "dos-route", EMPTY);
    dos_map_set_geojson(m, "dos-pins", EMPTY);
    dos_map_set_geojson(m, "dos-man", EMPTY);
    dos_map_set_geojson(m, "dos-stops", EMPTY);
    dos_map_set_geojson(m, "dos-results", EMPTY);

    dos_map_add_layer_json(m,
        "{\"id\":\"dos-route-casing\",\"type\":\"line\",\"source\":\"dos-route\","
        "\"layout\":{\"line-join\":\"round\",\"line-cap\":\"round\"},"
        "\"paint\":{\"line-color\":\"#0a1a45\",\"line-width\":" DOS_STYLE_ROUTE_CASING_WIDTH "}}");
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-route-line\",\"type\":\"line\",\"source\":\"dos-route\","
        "\"layout\":{\"line-join\":\"round\",\"line-cap\":\"round\"},"
        "\"paint\":{\"line-width\":" DOS_STYLE_ROUTE_LINE_WIDTH ","
        "\"line-color\":[\"match\",[\"get\",\"c\"],"
        "\"l\",\"#4a86ff\",\"m\",\"#f4b63f\",\"h\",\"#e8553d\",\"s\",\"#9b1c2e\",\"#4a86ff\"]}}");

    /* Highlighted turn segment + 3D road-aligned maneuver arrowhead */
    if (!s_arrow_ready) {
        dos_maneuver_arrow_render(s_arrow_px, MAN_ARROW_PX);
        s_arrow_ready = 1;
    }
    dos_map_set_image(m, "dos-arrow", s_arrow_px, MAN_ARROW_PX, MAN_ARROW_PX);
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-man-casing\",\"type\":\"line\",\"source\":\"dos-man\","
        "\"filter\":[\"==\",[\"get\",\"k\"],\"seg\"],"
        "\"layout\":{\"line-join\":\"round\",\"line-cap\":\"butt\"},"
        "\"paint\":{\"line-color\":\"#0a1a45\",\"line-width\":[\"interpolate\",[\"linear\"],[\"zoom\"],14,8,16,16,19,28]}}");
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-man-line\",\"type\":\"line\",\"source\":\"dos-man\","
        "\"filter\":[\"==\",[\"get\",\"k\"],\"seg\"],"
        "\"layout\":{\"line-join\":\"round\",\"line-cap\":\"butt\"},"
        "\"paint\":{\"line-color\":\"#ffffff\",\"line-width\":[\"interpolate\",[\"linear\"],[\"zoom\"],14,4,16,9,19,16]}}");
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-man-head\",\"type\":\"symbol\",\"source\":\"dos-man\","
        "\"filter\":[\"==\",[\"get\",\"k\"],\"head\"],"
        "\"layout\":{\"icon-image\":\"dos-arrow\",\"icon-rotate\":[\"get\",\"b\"],"
        "\"icon-rotation-alignment\":\"map\",\"icon-pitch-alignment\":\"map\","
        "\"icon-allow-overlap\":true,\"icon-ignore-placement\":true,"
        "\"icon-size\":[\"interpolate\",[\"linear\"],[\"zoom\"],14,0.45,19,1.1]}}");

    /* Intermediate stops + final destination with readable WCAG-halod names */
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-stop-dot\",\"type\":\"circle\",\"source\":\"dos-stops\","
        "\"paint\":{\"circle-radius\":[\"case\",[\"get\",\"dest\"],10,8],"
        "\"circle-color\":[\"case\",[\"get\",\"dest\"],\"#e8553d\",\"#f5c84c\"],"
        "\"circle-stroke-color\":\"#ffffff\",\"circle-stroke-width\":2.5}}");
    snprintf(b, sizeof b,
        "{\"id\":\"dos-stop-name\",\"type\":\"symbol\",\"source\":\"dos-stops\","
        "\"layout\":{\"text-field\":[\"get\",\"name\"],\"text-size\":13,\"text-max-width\":10,"
        "\"text-anchor\":\"top\",\"text-offset\":[0,1.1],\"text-font\":[%s]},"
        "\"paint\":{\"text-color\":\"#e8eef7\",\"text-halo-color\":\"#10141c\",\"text-halo-width\":1.8}}",
        font);
    dos_map_add_layer_json(m, b);

    /* Numbered POI search results + names */
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-result-dot\",\"type\":\"circle\",\"source\":\"dos-results\","
        "\"paint\":{\"circle-radius\":12,\"circle-color\":\"#8b5cf6\","
        "\"circle-stroke-color\":\"#ffffff\",\"circle-stroke-width\":2}}");
    snprintf(b, sizeof b,
        "{\"id\":\"dos-result-num\",\"type\":\"symbol\",\"source\":\"dos-results\","
        "\"layout\":{\"text-field\":[\"to-string\",[\"get\",\"n\"]],\"text-size\":13,\"text-font\":[%s],"
        "\"text-allow-overlap\":true,\"text-ignore-placement\":true},"
        "\"paint\":{\"text-color\":\"#ffffff\"}}",
        font);
    dos_map_add_layer_json(m, b);
    snprintf(b, sizeof b,
        "{\"id\":\"dos-result-name\",\"type\":\"symbol\",\"source\":\"dos-results\","
        "\"layout\":{\"text-field\":[\"get\",\"name\"],\"text-size\":13,\"text-max-width\":10,"
        "\"text-anchor\":\"top\",\"text-offset\":[0,1.3],\"text-font\":[%s]},"
        "\"paint\":{\"text-color\":\"#e8eef7\",\"text-halo-color\":\"#10141c\",\"text-halo-width\":1.8}}",
        font);
    dos_map_add_layer_json(m, b);

    /* Backwards-compatible generic pins */
    dos_map_add_layer_json(m,
        "{\"id\":\"dos-pin-dot\",\"type\":\"circle\",\"source\":\"dos-pins\","
        "\"paint\":{\"circle-radius\":[\"match\",[\"get\",\"k\"],\"dest\",9,\"charge\",8,7],"
        "\"circle-color\":[\"match\",[\"get\",\"k\"],\"dest\",\"#ffb25e\",\"charge\",\"#f5c84c\","
        "\"poi\",\"#c9b6ff\",\"#8b5cf6\"],\"circle-stroke-color\":\"#ffffff\",\"circle-stroke-width\":2}}");
}

nova_map_t *nova_map_create(double lat, double lon, const char *token, const char *cache,
                            uint32_t width, uint32_t height)
{
    nova_map_t *n = calloc(1, sizeof *n);
    const char *e3d = getenv("DOS_MAP_3D"), *ez = getenv("DOS_MAP_3D_MINZOOM"), *el = getenv("DOS_MAP_LABELS");
    bool has_tok = (token && token[0]);
    if (!n) return NULL;
    atomic_store(&s_free_style, !has_tok);
    atomic_store(&s_3d_buildings, !(e3d && !strcmp(e3d, "0")));
    atomic_store(&s_dense_pois, !(el && !strcmp(el, "0")));
    if (ez && *ez) {
        double mz = atof(ez);
        if (mz >= 12.0 && mz <= 20.0) atomic_store(&s_3d_minzoom_x100, (int)lround(mz * 100.0));
    }
    snprintf(n->style, sizeof n->style, "%s", has_tok ? STYLE_NIGHT : STYLE_FREE);
    if (token) snprintf(n->token, sizeof n->token, "%s", token);
    if (cache) snprintf(n->cache, sizeof n->cache, "%s", cache);
    dos_map_cfg_t cfg = {
        .width = width ? width : 1024, .height = height ? height : 600,
        .lat = lat, .lon = lon, .zoom = 16, .bearing = 0, .pitch = 0,
        .style_url = n->style,
        .access_token = n->token[0] ? n->token : NULL,
        .cache_path = n->cache[0] ? n->cache : NULL,
    };
    n->worker = dos_mapw_create(&cfg, add_layers);
    if (!n->worker) {
        free(n);
        return NULL;
    }
    return n;
}

void nova_map_destroy(nova_map_t *n)
{
    if (!n) return;
    dos_mapw_destroy(n->worker);
    free(n->clean);
    free(n->shown);
    free(n);
}

void nova_map_set_period(nova_map_t *n, uint32_t ms)
{
    if (n && n->worker) dos_mapw_set_period(n->worker, ms);
}

void nova_map_set_car(nova_map_t *n, double lat, double lon, double heading)
{
    if (!n || !n->worker) return;
    dos_mapw_set_car(n->worker, lat, lon, heading, 0);
}

void nova_map_follow(nova_map_t *n, int on, int heading_up, double zoom, double pitch,
                     double pad_top_px, double ease_ms)
{
    if (n && n->worker)
        dos_mapw_follow(n->worker, on, heading_up, zoom, pitch, pad_top_px, ease_ms);
}

void nova_map_set_route(nova_map_t *n, const char *geojson)
{
    if (n && n->worker)
        dos_mapw_set_geojson(n->worker, "dos-route", geojson && geojson[0] ? geojson : EMPTY);
}

void nova_map_set_pins(nova_map_t *n, const char *geojson)
{
    if (n && n->worker)
        dos_mapw_set_geojson(n->worker, "dos-pins", geojson && geojson[0] ? geojson : EMPTY);
}

void nova_map_set_stops(nova_map_t *n, const char *geojson)
{
    if (n && n->worker)
        dos_mapw_set_geojson(n->worker, "dos-stops", geojson && geojson[0] ? geojson : EMPTY);
}

void nova_map_set_results(nova_map_t *n, const char *geojson)
{
    if (n && n->worker)
        dos_mapw_set_geojson(n->worker, "dos-results", geojson && geojson[0] ? geojson : EMPTY);
}

void nova_map_set_maneuver(nova_map_t *n, const char *geojson)
{
    if (n && n->worker)
        dos_mapw_set_geojson(n->worker, "dos-man", geojson && geojson[0] ? geojson : EMPTY);
}

void nova_map_ease_camera(nova_map_t *n, double lat, double lon, double zoom, double bearing,
                          double pitch, double pad_top_px, double ms)
{
    if (n && n->worker)
        dos_mapw_camera_to(n->worker, lat, lon, zoom, bearing, pitch, pad_top_px, ms);
}

void nova_map_fit(nova_map_t *n, double south, double west, double north, double east, double pad, double ms)
{
    if (n && n->worker)
        dos_mapw_fit(n->worker, south, west, north, east, pad, ms);
}

void nova_map_camera(nova_map_t *n, double lat, double lon, double zoom, double ms)
{
    if (n && n->worker)
        dos_mapw_camera_to(n->worker, lat, lon, zoom, (double)NAN, 0, -1, ms);
}

const uint8_t *nova_map_take(nova_map_t *n, uint32_t *w, uint32_t *h, uint32_t *stride)
{
    dos_mapw_frame_t frame = {0};
    const uint8_t *px;
    size_t bytes;
    if (!n || !n->worker) return NULL;
    px = dos_mapw_take(n->worker, &frame);
    if (px && frame.w && frame.h && frame.stride) {
        bytes = (size_t)frame.stride * frame.h;
        if (!grow(&n->clean, &n->cap, bytes) || !grow(&n->shown, &n->cap, bytes)) return NULL;
        memcpy(n->clean, px, bytes);
        n->fw = frame.w;
        n->fh = frame.h;
        n->stride = frame.stride;
    } else if (!n->clean || !n->fw || frame.tag_seq == n->tag_seq) {
        return NULL;
    }
    bytes = (size_t)n->stride * n->fh;
    memcpy(n->shown, n->clean, bytes);
    if (frame.tag.car_on)
        stamp_puck(n->shown, n->fw, n->fh, n->stride, frame.tag.car_x, frame.tag.car_y, frame.tag.car_rot);
    n->tag_seq = frame.tag_seq;
    if (w) *w = n->fw;
    if (h) *h = n->fh;
    if (stride) *stride = n->stride;
    return n->shown;
}

int nova_map_failed(nova_map_t *n, char *why, size_t cap)
{
    if (!n || !n->worker) return 1;
    return dos_mapw_failed(n->worker, why, cap) ? 1 : 0;
}

void nova_map_prefetch(nova_map_t *n, const char *geometry_json, double min_zoom, double max_zoom)
{
    if (n && n->worker && geometry_json) dos_mapw_prefetch(n->worker, geometry_json, min_zoom, max_zoom);
}

void nova_map_move_by(nova_map_t *n, double dx, double dy)
{
    if (n && n->worker) dos_mapw_move_by(n->worker, dx, dy);
}

void nova_map_gesture(nova_map_t *n, int on)
{
    if (n && n->worker) dos_mapw_gesture(n->worker, on != 0);
}

void nova_map_scale_by(nova_map_t *n, double scale, double ax, double ay, double ms)
{
    if (n && n->worker) dos_mapw_scale_by(n->worker, scale, ax, ay, ms);
}

void nova_map_follow_zoom(nova_map_t *n, double delta_levels)
{
    if (n && n->worker) dos_mapw_follow_zoom(n->worker, delta_levels);
}

double nova_map_bearing(nova_map_t *n)
{
    return (n && n->worker) ? dos_mapw_bearing(n->worker) : 0.0;
}
