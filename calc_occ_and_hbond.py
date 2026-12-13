#!/usr/bin/env python3
"""Batch-recompute hydration-site descriptors from a raw trajectory.

输入：
  - hydration_sites.pdb : GIST output hydration sites PDB（每行一个 O HOH，坐标为位点中心）
  - 拓扑 + 轨迹          : 与跑 GIST 时完全相同的一套

输出 CSV 列：
  id,label,x,y,z,occupancy,hbonds_protein,hbonds_water,enclosure,nearest_residue

判据完全对齐 Rusterwater 源码 ：

  forcefield.rs  assign_default_atom_params()
      is_hbond_acceptor = element in {O, N, F}
      is_hbond_donor    = element in {N, O} and name not in {O, OD1, OD2, OE1, OE2, OXT}

  energy.rs  water_solute_hbond()
      1.8 <= d <= 3.5; 水作供体 O-H...A >= 130 deg; 蛋白作供体 d <= 3.35 直接成立
      每个极性原子最多 1

  energy.rs  water_water_hbond()
      1.5 <= d(O...O) <= 3.5; O-H...O >= 135 deg, 四种供体组合任一成立记 1
      每个邻居水最多 1

  hsa.rs
      Occ  = n_waters / n_frames              (截断 1.0)
      HBp  = sum_hb_prot / n_waters
      HBw  = sum_hb_wat  / n_waters
      enclosure = min(N_heavy(r<=6A)/22, 1.0)
      nearest_residue = 5.2 A 内全局最近的极性/非氢溶质原子的 "RESNAME:ATOM"

用法：
    python calc_occ_and_hbond.py \
        -p 4zlz_solv.prmtop -x 4zlz_prod.dcd \
        -s hydration_sites.pdb -o hydration_sites.csv --stride 1

说明：
1. enclosure / nearest_residue 用**拓扑坐标**（即加载后的第一帧，等同 RustWater 的
   `-t` 输入结构），不逐帧平均，因此不受 --stride 影响。
2. 水合位点归属用 |O - site| <= radius（默认 1.0 A）。RustWater 是"水 O 所在体素中心
   到 site 的距离 <= radius"，边界处会有 < 0.5 A 的差异。
3. 若盒子最小边长 < 28 A 会自动关闭预筛，速度会明显变慢。
"""

import argparse
import csv
import sys

import numpy as np

try:
    import MDAnalysis as mda
except ImportError:
    sys.exit("需要 MDAnalysis: conda install -c conda-forge mdanalysis")


WB_DMIN, WB_DMAX = 1.5, 3.5
WS_DMIN, WS_DMAX = 1.8, 3.5
WS_DONOR_MAX = 3.35
COS_HB_WW = -0.7071      # 135 deg
COS_HB_WS = -0.6428      # 130 deg
DONOR_EXCLUDE_O = {"O", "OD1", "OD2", "OE1", "OE2", "OXT"}
WATER_RESNAMES = "HOH WAT SOL TIP3 TIP3P SPCE SPC"
ION_RESNAMES = "NA CL K MG CA ZN SOD CLA POT CAL"


def element_of(name: str) -> str:
    n = name.strip().upper()
    if n.startswith(("CL", "BR")):
        return n[:2]
    return n[0] if n else ""


def mic(v: np.ndarray, box: np.ndarray) -> np.ndarray:
    return v - box * np.round(v / box)


def cos_angle(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> np.ndarray:
    """Vectorised cosine of angle a-b-c; any argument may be (3,) or (m,3)."""
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    c = np.asarray(c, dtype=float)
    if a.ndim == 1:
        a = a[None, :]
    if b.ndim == 1:
        b = b[None, :]
    if c.ndim == 1:
        c = c[None, :]
    m = max(len(a), len(b), len(c))
    a = np.broadcast_to(a, (m, 3))
    b = np.broadcast_to(b, (m, 3))
    c = np.broadcast_to(c, (m, 3))
    u = a - b
    v = c - b
    nu = np.linalg.norm(u, axis=1)
    nv = np.linalg.norm(v, axis=1)
    denom = nu * nv
    out = np.full(m, 2.0)
    ok = denom > 1e-9
    out[ok] = (u[ok] * v[ok]).sum(1) / denom[ok]
    return out


def read_sites(path: str):
    sites = []
    with open(path) as fh:
        for line in fh:
            if line[:6] in ("ATOM  ", "HETATM"):
                resid = int(line[22:26])
                xyz = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
                sites.append((resid, np.array(xyz, dtype=float)))
    if not sites:
        sys.exit(f"{path} 里没有 ATOM/HETATM 记录")
    return sites


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-p", "--topology", required=True)
    ap.add_argument("-x", "--trajectory", required=True)
    ap.add_argument("-s", "--sites", default="hydration_sites.pdb")
    ap.add_argument("-o", "--out", default="hydration_sites.csv")
    ap.add_argument("--radius", type=float, default=1.0)
    ap.add_argument("--stride", type=int, default=1)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--stop", type=int, default=None)
    args = ap.parse_args()

    site_list = read_sites(args.sites)
    labels = [f"W{rid}" for rid, _ in site_list]
    sites = np.array([xyz for _, xyz in site_list])
    ns = len(sites)
    print(f"loaded {ns} sites from {args.sites}")

    u = mda.Universe(args.topology, args.trajectory)

    # ---------- 水 ----------
    water_sel = u.select_atoms("resname " + WATER_RESNAMES)
    o_idx, h1_idx, h2_idx = [], [], []
    for res in water_sel.residues:
        names = {a.name.upper(): a.index for a in res.atoms}
        o = names.get("O") or names.get("OH2") or names.get("OW")
        h1 = names.get("H1") or names.get("H") or names.get("HW1")
        h2 = names.get("H2") or names.get("HW2")
        if o is not None and h1 is not None and h2 is not None:
            o_idx.append(o)
            h1_idx.append(h1)
            h2_idx.append(h2)
    if not o_idx:
        sys.exit("没找到三点水（O + 2H），检查 resname 或确认轨迹含显式氢")
    o_idx = np.asarray(o_idx)
    h1_idx = np.asarray(h1_idx)
    h2_idx = np.asarray(h2_idx)
    n_wat = len(o_idx)
    print(f"waters = {n_wat}")

    # ---------- 溶质（非水、非离子） ----------
    solute = u.select_atoms(
        "not resname " + WATER_RESNAMES + " and not resname " + ION_RESNAMES
    )
    sol_idx = solute.indices
    sol_names = np.array([a.name.strip().upper() for a in solute.atoms])
    sol_elem = np.array([(a.element or element_of(a.name)).strip().upper()
                         for a in solute.atoms])
    sol_resname = np.array([a.resname.strip() for a in solute.atoms])
    sol_resid = np.array([a.resid for a in solute.atoms])
    sol_residx = np.array([a.resindex for a in solute.atoms])

    is_acc_all = np.isin(sol_elem, ["O", "N", "F"])
    is_don_all = np.isin(sol_elem, ["N", "O"]) & ~np.isin(sol_names, list(DONOR_EXCLUDE_O))
    polar_mask = is_acc_all | is_don_all
    pol_idx = sol_idx[polar_mask]
    pol_is_acc = is_acc_all[polar_mask]
    pol_is_don = is_don_all[polar_mask]
    heavy_mask = sol_elem != "H"
    heavy_idx = sol_idx[heavy_mask]
    print(f"solute atoms = {len(sol_idx)}  heavy = {len(heavy_idx)}  "
          f"polar = {len(pol_idx)}")

    # ---------- enclosure / nearest（拓扑坐标） ----------
    top_pos = u.atoms.positions.copy()
    enclosure = np.zeros(ns)
    nearest = []
    for i, site in enumerate(sites):
        d_heavy = np.linalg.norm(top_pos[heavy_idx] - site, axis=1)
        enclosure[i] = min(float((d_heavy <= 6.0).sum()) / 22.0, 1.0)

        d_all = np.linalg.norm(top_pos[sol_idx] - site, axis=1)
        within = np.nonzero(d_all <= 5.2)[0]
        if len(within) == 0:
            nearest.append("NONE")
            continue
        order = within[np.argsort(d_all[within])]
        seen = set()
        pick = None
        for k in order:
            r = sol_residx[k]
            if r in seen:
                continue
            seen.add(r)
            pick = k
            break
        nearest.append(f"{sol_resname[pick]}{sol_resid[pick]}:{sol_names[pick]}")

    # ---------- 轨迹 ----------
    stop = args.stop if args.stop is not None else len(u.trajectory)
    rad2 = args.radius ** 2
    count = np.zeros(ns)
    sum_p = np.zeros(ns)
    sum_w = np.zeros(ns)
    n_frames = 0

    site_lo = sites.min(0)
    site_hi = sites.max(0)

    for ts in u.trajectory[args.start:stop:args.stride]:
        n_frames += 1
        box = np.asarray(u.dimensions[:3], dtype=float) if u.dimensions is not None \
            else np.array([1e6, 1e6, 1e6])
        if not np.all(box > 0):
            box = np.array([1e6, 1e6, 1e6])
        pos = u.atoms.positions
        O = pos[o_idx]

        # 预筛：水合位点集中在蛋白内部时，可把候选水从数万降到数百
        buf = 12.0
        if box.min() > 2 * buf + 4:
            lo = site_lo - buf
            hi = site_hi + buf
            sel = np.all((O >= lo) & (O <= hi), axis=1)
            cand = np.nonzero(sel)[0]
        else:
            cand = np.arange(n_wat)

        if len(cand) == 0:
            continue

        Oc = O[cand]
        D = Oc[None, :, :] - sites[:, None, :]            # (ns, nc, 3)
        D -= box * np.round(D / box)
        r2 = np.einsum("ijk,ijk->ij", D, D)
        si, ci = np.nonzero(r2 <= rad2)
        if len(si) == 0:
            continue

        for s, c in zip(si, ci):
            j = cand[c]
            O_j = sites[s] + D[s, c]
            H1_j = O_j + mic(pos[h1_idx[j]] - pos[o_idx[j]], box)
            H2_j = O_j + mic(pos[h2_idx[j]] - pos[o_idx[j]], box)
            count[s] += 1.0

            # ---- HBp ----
            dp = mic(pos[pol_idx] - O_j, box)
            rp = np.linalg.norm(dp, axis=1)
            pc = np.nonzero((rp >= WS_DMIN) & (rp <= WS_DMAX))[0]
            if len(pc):
                ap = O_j + dp[pc]
                c1 = cos_angle(O_j, H1_j, ap)
                c2 = cos_angle(O_j, H2_j, ap)
                acc_ok = pol_is_acc[pc] & ((c1 <= COS_HB_WS) | (c2 <= COS_HB_WS))
                don_ok = pol_is_don[pc] & (rp[pc] <= WS_DONOR_MAX)
                sum_p[s] += float(np.count_nonzero(acc_ok | don_ok))

            # ---- HBw ----
            dw = mic(Oc - O_j, box)
            rw = np.linalg.norm(dw, axis=1)
            wc = np.nonzero((rw >= WB_DMIN) & (rw <= WB_DMAX))[0]
            wc = wc[wc != c]
            if len(wc):
                ok = O_j + dw[wc]
                h1k = ok + np.array([mic(pos[h1_idx[jj]] - pos[o_idx[jj]], box)
                                     for jj in cand[wc]])
                h2k = ok + np.array([mic(pos[h2_idx[jj]] - pos[o_idx[jj]], box)
                                     for jj in cand[wc]])
                good = (
                    (cos_angle(O_j, H1_j, ok) <= COS_HB_WW)
                    | (cos_angle(O_j, H2_j, ok) <= COS_HB_WW)
                    | (cos_angle(ok, h1k, O_j) <= COS_HB_WW)
                    | (cos_angle(ok, h2k, O_j) <= COS_HB_WW)
                )
                sum_w[s] += float(np.count_nonzero(good))

        if n_frames % 500 == 0:
            filled = int((count > 0).sum())
            print(f"  frame {n_frames}: sites with water = {filled}/{ns}", flush=True)

    # ---------- 汇总 ----------
    rows = []
    print("\nid,label,x,y,z,occupancy,hbonds_protein,hbonds_water,enclosure,nearest_residue")
    for i in range(ns):
        occ = min(count[i] / n_frames, 1.0) if n_frames else 0.0
        hbp = sum_p[i] / count[i] if count[i] > 0 else 0.0
        hbw = sum_w[i] / count[i] if count[i] > 0 else 0.0
        row = [i + 1, labels[i],
               f"{sites[i,0]:.3f}", f"{sites[i,1]:.3f}", f"{sites[i,2]:.3f}",
               f"{occ:.3f}", f"{hbp:.2f}", f"{hbw:.2f}",
               f"{enclosure[i]:.2f}", nearest[i]]
        rows.append(row)
        print(",".join(str(x) for x in row))

    with open(args.out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "label", "x", "y", "z", "occupancy",
                    "hbonds_protein", "hbonds_water", "enclosure", "nearest_residue"])
        w.writerows(rows)
    print(f"\nwrote {args.out}  ({len(rows)} sites, {n_frames} frames)")


if __name__ == "__main__":
    main()
