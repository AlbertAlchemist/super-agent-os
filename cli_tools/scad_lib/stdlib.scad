// stdlib.scad —— Agent OS 的 OpenSCAD 标准库
//
// 这个库存在的理由只有两条，都是模型自己写十次错八次的事：
//   1. 东西必须**坐在 Z=0 的打印床上**（所有模块的底面都在 z=0）
//   2. 相接的两个件必须**有重叠**，不能只是碰在一起（面对面接触在 CSG 里
//      得到的是非 2-manifold 的壳，切片器会报错）
// 所以每个模块都默认往接缝里塞一点 EPS 的重叠量。
//
// 用法： include <stdlib.scad>

EPS = 0.01;      // 接缝重叠量：够让 CSG 判定为实体相交，又不影响尺寸
$fn = 64;        // 默认圆滑度

// ─────────────────────────────────────────────────────── 基础板件
// 一块坐在 Z=0 上的板。center 只作用于 XY，Z 永远从 0 往上长。
module plate(size, center = true) {
    s = is_list(size) ? size : [size, size, size];
    translate([center ? -s[0] / 2 : 0, center ? -s[1] / 2 : 0, 0])
        cube([s[0], s[1], s[2]]);
}

// 倒圆角的板（四个立边倒角），同样坐在 Z=0 上。
module rounded_plate(size, r = 3, center = true) {
    s = is_list(size) ? size : [size, size, size];
    rr = min(r, s[0] / 2 - EPS, s[1] / 2 - EPS);
    translate([center ? -s[0] / 2 : 0, center ? -s[1] / 2 : 0, 0])
        linear_extrude(height = s[2])
            offset(r = rr) offset(delta = -rr)
                square([s[0], s[1]]);
}

// 一块倾斜的板，但**底部仍然贴着 Z=0**（手机支架、书立的靠背用这个）。
// angle 是与 XY 平面的夹角，90 = 直立。
module leaning_plate(size, angle = 70, center = true) {
    s = is_list(size) ? size : [size, size, size];
    a = max(5, min(90, angle));
    translate([center ? -s[0] / 2 : 0, 0, 0])
        rotate([90 - a, 0, 0])
            translate([0, 0, -s[2] / 2])
                cube([s[0], s[1], s[2]]);
}

// 沿着一块板的边缘立起来的挡边（laptop 立架、笔筒口沿）。
module lip(length, height, thickness = 2, center = true) {
    translate([center ? -length / 2 : 0, -thickness / 2, 0])
        cube([length, thickness, height]);
}

// ─────────────────────────────────────────────── 加强与过渡
// 1/4 圆角过渡条：填在两个垂直面的内角上，长度沿 X。
module fillet(length, r = 3) {
    translate([-length / 2, 0, 0])
        rotate([0, 90, 0])
            linear_extrude(height = length)
                difference() {
                    square([r, r]);
                    translate([r, r]) circle(r = r);
                }
}

// 三角形加强筋：立在 XZ 平面上，直角在原点。
module gusset(w, h, thickness = 3) {
    translate([0, -thickness / 2, 0])
        rotate([90, 0, 0])
            linear_extrude(height = thickness)
                polygon([[0, 0], [w, 0], [0, h]]);
}

// ─────────────────────────────────────────────────── 减材工具
// 贯穿的螺丝孔（沉头可选）。用在 difference() 里。
module screw_hole(d = 3, depth = 20, head_d = 0, head_h = 0) {
    translate([0, 0, -EPS]) cylinder(d = d, h = depth + 2 * EPS);
    if (head_d > 0)
        translate([0, 0, depth - head_h]) cylinder(d1 = d, d2 = head_d, h = head_h + EPS);
}

// 长条槽（滑槽、走线槽）。用在 difference() 里。
module slot_cutter(length, width, depth) {
    translate([-length / 2, 0, -EPS])
        hull() {
            translate([width / 2, 0, 0]) cylinder(d = width, h = depth + 2 * EPS);
            translate([length - width / 2, 0, 0]) cylinder(d = width, h = depth + 2 * EPS);
        }
}

// 一圈均布的孔（用在 difference() 里）：法兰、挂环、透气孔
module hole_ring(count = 6, radius = 20, d = 4, depth = 10) {
    for (i = [0 : count - 1])
        rotate([0, 0, i * 360 / count])
            translate([radius, 0, -EPS])
                cylinder(d = d, h = depth + 2 * EPS);
}

// 筒壁上的一排孔（笔筒透气/减重）。用在 difference() 里。
module wall_holes(d_outer, height, hole_d = 8, rows = 2, count = 8) {
    for (row = [0 : rows - 1])
        for (i = [0 : count - 1])
            rotate([0, 0, i * 360 / count + row * 180 / count])
                translate([0, 0, height * (row + 1) / (rows + 1)])
                    rotate([90, 0, 0])
                        translate([0, 0, -d_outer])
                            cylinder(d = hole_d, h = d_outer * 2);
}

// ───────────────────────────────────────────────────── 常用实体
// 空心圆筒，坐在 Z=0 上。
module tube(d_outer, height, wall = 2) {
    difference() {
        cylinder(d = d_outer, h = height);
        translate([0, 0, -EPS])
            cylinder(d = max(0.1, d_outer - 2 * wall), h = height + 2 * EPS);
    }
}

// 杯/笔筒：有底、有壁，坐在 Z=0 上。底厚单独给。
module cup(d_outer, height, wall = 2.4, floor_t = 2.4) {
    difference() {
        cylinder(d = d_outer, h = height);
        translate([0, 0, floor_t])
            cylinder(d = max(0.1, d_outer - 2 * wall), h = height - floor_t + EPS);
    }
}

// 铭牌：一块带圆角的板 + 凸起的文字（钥匙扣、标签）。
// 文字是**凸起**的，比凹刻好打印。
module plaque(text_string, size = [60, 20, 3], text_size = 8, text_h = 1.2, r = 3) {
    union() {
        rounded_plate(size, r = r);
        translate([0, 0, size[2] - EPS])
            linear_extrude(height = text_h + EPS)
                text(text_string, size = text_size, halign = "center",
                     valign = "center", font = "Liberation Sans:style=Bold");
    }
}

// 直齿圆柱齿轮。坐在 Z=0 上，中心在原点。
// teeth 齿数，module_size 模数（齿的大小），thickness 厚度，bore 中心孔直径。
module gear(teeth = 16, module_size = 2, thickness = 6, bore = 5, pressure_angle = 20) {
    n = max(6, floor(teeth));
    m = module_size;
    r_pitch = n * m / 2;
    r_outer = r_pitch + m;
    r_root = r_pitch - 1.25 * m;
    r_base = r_pitch * cos(pressure_angle);

    difference() {
        union() {
            cylinder(r = max(0.1, r_root), h = thickness);
            for (i = [0 : n - 1])
                rotate([0, 0, i * 360 / n])
                    _gear_tooth(r_root, r_base, r_pitch, r_outer, n, thickness);
        }
        if (bore > 0)
            translate([0, 0, -EPS]) cylinder(d = bore, h = thickness + 2 * EPS);
    }
}

// 单个齿：用梯形近似渐开线，够打印也够看。
module _gear_tooth(r_root, r_base, r_pitch, r_outer, n, thickness) {
    // 齿在节圆上占的半角
    half_pitch = 180 / n / 2;
    // 齿顶收窄，形成梯形齿廓
    tip = half_pitch * 0.55;
    linear_extrude(height = thickness)
        polygon([
            [r_root * cos(-half_pitch * 1.15), r_root * sin(-half_pitch * 1.15)],
            [r_pitch * cos(-half_pitch), r_pitch * sin(-half_pitch)],
            [r_outer * cos(-tip), r_outer * sin(-tip)],
            [r_outer * cos(tip), r_outer * sin(tip)],
            [r_pitch * cos(half_pitch), r_pitch * sin(half_pitch)],
            [r_root * cos(half_pitch * 1.15), r_root * sin(half_pitch * 1.15)],
        ]);
}
