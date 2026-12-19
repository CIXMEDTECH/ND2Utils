import { useRef, useState } from "react";
import type { Comet, CometResult } from "../../lib/api";

export type CometTool = "select" | "add" | "delete";

export type CometSeed = { point: [number, number] } | { polygon: [number, number][] };

/** Outline used for hit tests and drawing: the hull of measured comets, else the traced outline. */
export const cometShape = (c: Comet) => (c.hull ?? c.outline) as [number, number][];

function inside(x: number, y: number, poly: [number, number][]): boolean {
  let hit = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const [xi, yi] = poly[i];
    const [xj, yj] = poly[j];
    if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) hit = !hit;
  }
  return hit;
}

function area(poly: [number, number][]): number {
  let a = 0;
  poly.forEach(([x, y], i) => {
    const [nx, ny] = poly[(i + 1) % poly.length];
    a += x * ny - nx * y;
  });
  return Math.abs(a) / 2;
}

export function centreOf(c: Comet): [number, number] {
  const pts = cometShape(c);
  return [pts.reduce((s, p) => s + p[0], 0) / pts.length, pts.reduce((s, p) => s + p[1], 0) / pts.length];
}

/** The comet at an image point; the smallest when outlines overlap. */
export function cometAt(comets: Comet[], x: number, y: number): Comet | null {
  let best: Comet | null = null;
  let bestArea = Infinity;
  for (const c of comets) {
    const pts = cometShape(c);
    if (pts.length < 3 || !inside(x, y, pts)) continue;
    const a = area(pts);
    if (a < bestArea) [best, bestArea] = [c, a];
  }
  return best;
}

/**
 * Comet outlines over the image, and the tools that edit them: "select" clicks a comet to look at
 * it (dragging pans); "add" clicks a comet that was missed, or draws around it (to split comets that
 * touch); "delete" clicks a comet, or draws around several.
 */
export function CometOverlay({
  shown,
  deleted,
  tool,
  editable,
  selectedKey,
  hoverKey,
  color,
  onSelect,
  onHover,
  onAdd,
  onDelete,
}: {
  shown: CometResult;
  deleted: Set<number>;
  tool: CometTool;
  /** False for a preview: nothing to edit yet. */
  editable: boolean;
  selectedKey: number | null;
  hoverKey: number | null;
  color: (status: string) => string;
  onSelect: (key: number | null) => void;
  onHover: (key: number | null) => void;
  onAdd: (seed: CometSeed) => void;
  /** Toggle one comet (a click) or delete all of them (drawn around). */
  onDelete: (keys: number[], toggle: boolean) => void;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const stroke = useRef<{ points: [number, number][]; x: number; y: number; far: boolean } | null>(null);
  const [drawn, setDrawn] = useState<[number, number][] | null>(null);
  const drawing = editable && tool !== "select";

  const toImage = (e: React.PointerEvent): [number, number] => {
    const r = svgRef.current?.getBoundingClientRect();
    if (!r || !r.width || !r.height) return [0, 0];
    return [((e.clientX - r.left) / r.width) * shown.width, ((e.clientY - r.top) / r.height) * shown.height];
  };

  function finish(e: React.PointerEvent) {
    const s = stroke.current;
    stroke.current = null;
    setDrawn(null);
    if (!s) return;
    if (!s.far) {
      const [x, y] = toImage(e);
      const hit = cometAt(shown.comets, x, y);
      if (tool === "add") onAdd({ point: [x, y] });
      else if (hit) onDelete([hit.key], true);
      return;
    }
    const step = Math.ceil(s.points.length / 400);
    const poly = s.points.filter((_, i) => i % step === 0);
    if (poly.length < 3 || area(poly) < 30) return;
    if (tool === "add") onAdd({ polygon: poly });
    else {
      const keys = shown.comets.filter((c) => c.status !== "invalid" && !deleted.has(c.key) && inside(...centreOf(c), poly)).map((c) => c.key);
      if (keys.length) onDelete(keys, false);
    }
  }

  const stroked = drawn && drawn.length > 1 ? drawn.map((p) => p.join(",")).join(" ") : null;
  return (
    <svg ref={svgRef} viewBox={`0 0 ${shown.width} ${shown.height}`} className="absolute inset-0 h-full w-full" preserveAspectRatio="none">
      {shown.comets.map((c) => {
        const status = deleted.has(c.key) ? "deleted" : c.status;
        const stroke = color(status);
        const pts = cometShape(c);
        const active = c.key === selectedKey || c.key === hoverKey;
        return (
          <g
            key={c.key}
            data-no-pan
            style={{ pointerEvents: drawing ? "none" : "auto", cursor: "pointer" }}
            onClick={(e) => {
              e.stopPropagation();
              onSelect(c.key);
            }}
            onMouseEnter={() => onHover(c.key)}
            onMouseLeave={() => onHover(null)}
          >
            <polygon
              points={pts.map((p) => p.join(",")).join(" ")}
              fill={c.key === selectedKey ? `${stroke}33` : active ? `${stroke}1a` : "transparent"}
              stroke={c.key === selectedKey ? "#ffffff" : stroke}
              strokeWidth={c.key === selectedKey ? 2.5 : active ? 2 : 1.5}
              strokeDasharray={status === "deleted" ? "6 4" : editable ? undefined : "2 2"}
              vectorEffect="non-scaling-stroke"
            />
            {c.head && status !== "invalid" && (
              <circle cx={c.head.cx} cy={c.head.cy} r={c.head.r} fill="none" stroke={status === "deleted" ? stroke : "#22c55e"} strokeWidth={1.3} vectorEffect="non-scaling-stroke" />
            )}
            {c.num && (
              <text x={Math.max(...pts.map((p) => p[0])) + 4} y={Math.min(...pts.map((p) => p[1])) + 14} fill={stroke} fontSize={Math.max(12, shown.width / 70)} fontWeight={600}>
                {c.num}
                {c.manual ? "*" : ""}
              </text>
            )}
          </g>
        );
      })}
      {drawing && (
        <rect
          data-no-pan
          x={0}
          y={0}
          width={shown.width}
          height={shown.height}
          fill="transparent"
          style={{ pointerEvents: "auto", cursor: "crosshair" }}
          onPointerDown={(e) => {
            if (e.button !== 0) return;
            e.currentTarget.setPointerCapture(e.pointerId);
            stroke.current = { points: [toImage(e)], x: e.clientX, y: e.clientY, far: false };
          }}
          onPointerMove={(e) => {
            const s = stroke.current;
            if (!s) {
              const [x, y] = toImage(e);
              onHover(cometAt(shown.comets, x, y)?.key ?? null);
              return;
            }
            if (Math.hypot(e.clientX - s.x, e.clientY - s.y) > 6) s.far = true;
            s.points.push(toImage(e));
            if (s.far) setDrawn([...s.points]);
          }}
          onPointerUp={finish}
          onPointerCancel={() => {
            stroke.current = null;
            setDrawn(null);
          }}
          onPointerLeave={() => !stroke.current && onHover(null)}
        />
      )}
      {stroked && (
        <polyline
          points={stroked}
          fill={tool === "add" ? "#22c55e1f" : "#ef44441f"}
          stroke={tool === "add" ? "#22c55e" : "#ef4444"}
          strokeWidth={2}
          strokeDasharray={tool === "delete" ? "6 4" : undefined}
          vectorEffect="non-scaling-stroke"
          style={{ pointerEvents: "none" }}
        />
      )}
    </svg>
  );
}
