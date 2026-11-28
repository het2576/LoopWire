"use client";

import QRCode from "qrcode";
import { useMemo } from "react";

const FINDER = 7; // finder patterns are 7×7 modules in three corners

/** QR as a crisp SVG with rounded modules, rounded finder eyes and the
 * Loopwire mark in the middle. Error correction H (30%) leaves plenty of
 * headroom for the cleared centre. Always dark-on-light: inverted QR codes
 * fail on a lot of phone cameras, so dark mode keeps a paper tile. */
export default function QrCode({ value, size = 208, label }: { value: string; size?: number; label: string }) {
  const { n, dots, hole } = useMemo(() => {
    const qr = QRCode.create(value, { errorCorrectionLevel: "H" });
    const n = qr.modules.size;
    const hole = Math.max(5, Math.round(n * 0.22) | 1); // odd, so it centres on a module
    const lo = (n - hole) / 2;
    const inFinder = (r: number, c: number) =>
      (r < FINDER && c < FINDER) || (r < FINDER && c >= n - FINDER) || (r >= n - FINDER && c < FINDER);
    const dots: [number, number][] = [];
    for (let r = 0; r < n; r++)
      for (let c = 0; c < n; c++)
        if (qr.modules.data[r * n + c] && !inFinder(r, c) && !(r >= lo && r < lo + hole && c >= lo && c < lo + hole))
          dots.push([r, c]);
    return { n, dots, hole };
  }, [value]);

  const quiet = 2;
  const view = n + quiet * 2;
  const eyes: [number, number][] = [
    [0, 0],
    [0, n - FINDER],
    [n - FINDER, 0],
  ];
  const mid = view / 2;

  return (
    <svg
      role="img"
      aria-label={label}
      viewBox={`0 0 ${view} ${view}`}
      width={size}
      height={size}
      className="block rounded-2xl bg-[#fffdf7]"
      shapeRendering="geometricPrecision"
    >
      <g transform={`translate(${quiet} ${quiet})`} fill="#11120f">
        {dots.map(([r, c]) => (
          <rect key={`${r}-${c}`} x={c + 0.08} y={r + 0.08} width={0.84} height={0.84} rx={0.3} />
        ))}
        {eyes.map(([r, c]) => (
          <g key={`eye-${r}-${c}`}>
            <rect x={c + 0.5} y={r + 0.5} width={6} height={6} rx={1.7} fill="none" stroke="#11120f" strokeWidth={1} />
            <rect x={c + 2} y={r + 2} width={3} height={3} rx={0.9} fill="#ed482f" />
          </g>
        ))}
      </g>
      {/* centre mark: the Loopwire diamond */}
      <rect x={mid - hole / 2 + 0.4} y={mid - hole / 2 + 0.4} width={hole - 0.8} height={hole - 0.8} rx={1.4} fill="#11120f" />
      <g transform={`translate(${mid} ${mid}) rotate(45)`}>
        <rect x={-hole * 0.17 + 0.45} y={-hole * 0.17 + 0.45} width={hole * 0.34} height={hole * 0.34} fill="#ffd833" />
        <rect x={-hole * 0.17} y={-hole * 0.17} width={hole * 0.34} height={hole * 0.34} fill="#ed482f" />
        <rect x={-hole * 0.04} y={-hole * 0.04} width={hole * 0.08} height={hole * 0.08} fill="#11120f" />
      </g>
    </svg>
  );
}
