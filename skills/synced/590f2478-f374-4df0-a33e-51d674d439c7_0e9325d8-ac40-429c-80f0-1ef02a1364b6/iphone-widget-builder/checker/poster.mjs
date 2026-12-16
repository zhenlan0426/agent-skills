import { pieces } from "../picture.mjs";
import { quote } from "./values.mjs";
import { areaOf, lettersOf, placed, shared, strength } from "./paint.mjs";
const CLEAR = 5;
export const isPoster = (tree) => tree.children[0]?.props.id === "poster-art";
const boxOf = ({ t, local: [x, y, w, h] }) => placed(t, [x, y, x + w, y + h]);
function distanceTo([a, b, c, d], x, y) {
  const t = Math.max(0, Math.min(1, ((x - a) * (c - a) + (y - b) * (d - b)) / ((c - a) ** 2 + (d - b) ** 2 || 1)));
  return Math.hypot(a + t * (c - a) - x, b + t * (d - b) - y);
}
function meets([a, b, c, d], [left, top, right, bottom]) {
  if (Math.max(a, c) < left || Math.min(a, c) > right || Math.max(b, d) < top || Math.min(b, d) > bottom)
    return false;
  const sides = [left, right].flatMap((x) => [top, bottom].map((y) => (c - a) * (y - b) - (d - b) * (x - a)));
  return Math.min(...sides) <= 0 && Math.max(...sides) >= 0;
}
function layerOf({ props }, frame) {
  const isLine = props.stroke !== undefined, half = (props.lineWidth ?? 1) / 2, edges = pieces("path", frame, props.d).flatMap(({ points, isClosed }) => points.slice(0, isLine && !isClosed ? -1 : undefined).map((point, i) => [...point, ...points[(i + 1) % points.length]])), winding = (x, y) => edges.reduce((n, [a, b, c, d]) => n + (b <= y !== d <= y && a + (y - b) / (d - b) * (c - a) > x ? Math.sign(d - b) : 0), 0);
  return {
    crosses: ([l, t, r, b]) => isLine && edges.some((edge) => meets(edge, [l - half, t - half, r + half, b + half])),
    tone: JSON.stringify(props.stroke ?? props.fill),
    paints: (x, y) => isLine ? edges.some((edge) => distanceTo(edge, x, y) < Math.max(2, half)) : winding(x, y) !== 0
  };
}
function touched(tree, layout, family) {
  const [W, H] = layout.size, layers = tree.children[0].children.map((node) => layerOf(node, [0, 0, W, H])), ground = JSON.stringify(tree.props.containerBackground?.linear?.[0]), toneAt = (x, y) => layers.findLast((layer) => layer.paints(x, y))?.tone ?? ground, ops = (layout.paint ?? []).filter((op) => Array.isArray(op.local) && strength(op) >= 0.08), ofButton = (op) => layout.controls.some((c) => (op.path + ".").startsWith(c.path + ".")) || layout.dimmed.some((c) => c.path === op.path + ".0"), buttons = ops.filter((op) => op.op === "fill" && strength(op) > 0.9 && op.local[3] >= 28 && ofButton(op)).map(boxOf), namedButtons = (inset) => buttons.map(([l, t, r, b]) => ["a button", [l + inset, t + inset, r - inset, b - inset]]), allWords = ops.flatMap((op) => op.op === "text" ? lettersOf(op).map((box) => [quote(op.lines[0].text, 16), box]) : op.op === "symbol" ? [["an icon", boxOf(op)]] : []), words = allWords.filter(([, box]) => !buttons.some((button) => shared(button, box) > areaOf(box) / 2)), along = (from, to) => [0.1, 0.3, 0.5, 0.7, 0.9].map((k) => from + (to - from) * k);
  const found = [...words, ...family === "small" ? [] : namedButtons(0)].flatMap(([name, [l, t, r, b]]) => {
    const own = toneAt((l + r) / 2, (t + b) / 2), around = [
      ...[t - CLEAR, b + CLEAR].flatMap((y) => along(l, r).map((x) => [x, y])),
      ...[l - CLEAR, r + CLEAR].flatMap((x) => along(t, b).map((y) => [x, y]))
    ], hit = around.find(([x, y]) => x > 0 && y > 0 && x < W && y < H && toneAt(x, y) !== own);
    return hit ? [name + " at x " + hit.map(Math.round).join(", y ")] : [];
  });
  if (found.length)
    return { id: "T21", text: "an edge of the art touches " + found.slice(0, 3).join("; ") + ". Keep 10 pt clear: move the words or the art. Drop no fact" };
  const crossed = [...allWords, ...namedButtons(6)].find(([, box]) => layers.some((layer) => layer.crosses(box)));
  if (crossed)
    return { id: "T21", text: "on a tinted Home Screen a hidden line or rim of the art runs through " + crossed[0] + ". End it sooner, or take it off that shape" };
}
function allFaint(tree, family) {
  if (family !== "small" && tree.children[0].children.every((node) => node.props.stroke === undefined))
    return { id: "T22", text: "on a tinted Home Screen all of the art goes faint. Give its main shape `rim: true`" };
}
export function forPoster(lines, tree, layout, family) {
  return [
    ...lines.filter((line) => !["D9", "G5", "G11", "G12", "T13", "T19"].includes(line.id)),
    ...[layout && touched(tree, layout, family), allFaint(tree, family)].filter(Boolean).map((line) => ({ ...line, isOwn: true }))
  ];
}
