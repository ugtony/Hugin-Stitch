#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pure-Rotation Indoor Panorama (Robust) – Hugin CLI 驅動
- 以「原地水平純旋轉」為假設，降低自由度、限制配對範圍、清理錯配，
  再用「姿態異常 + warped 長寬比」找出最長穩定子段，最後高質量輸出。
- 可跨平台：Windows / Linux 皆可（請將 Hugin bin 加入 PATH 或用 --hugin_bin 指定）

主要步驟：
  PASS1:
    a) 建立全段 PTO（僅相鄰配對）→ 嚴 cpclean → 純旋轉鎖定 → 初步優化
    b) 低寬 warped 預覽（避免畫布爆大）
    c) 依 Δyaw/Δpitch/Δroll + warped 長寬比找出最長穩定區段
  PASS2:
    d) 只用穩定子段重建 PTO → 幾何優化 → 最終 warp + blend

需求：
  - Hugin: pto_gen, cpfind, cpclean, pto_var, autooptimiser, pano_modify, nona, enblend
"""

from pathlib import Path
import argparse, os, sys, shutil, subprocess, json, math
import configparser

# ------------------------- 工具函式 -------------------------

def run(cmd, check=True, quiet=False):
    print(">>>", " ".join(map(str, cmd)))
    if quiet:
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, text=True)
    else:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(p.stdout)
    if check and p.returncode != 0:
        raise RuntimeError("Command failed: " + " ".join(map(str, cmd)))
    return p

def read_pto_ypr(pto_path: Path):
    """從 PTO 讀取每張影像的 yaw/pitch/roll（y/p/r），回傳 list[dict] 依影像順序。"""
    ypr = []
    for line in pto_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("i "):
            rec = {"y": None, "p": None, "r": None, "name": None}
            parts = line.split()
            for tk in parts:
                if tk.startswith("y"):
                    try: rec["y"] = float(tk[1:])
                    except: pass
                elif tk.startswith("p"):
                    try: rec["p"] = float(tk[1:])
                    except: pass
                elif tk.startswith("r"):
                    try: rec["r"] = float(tk[1:])
                    except: pass
                elif tk.startswith('n"') and tk.endswith('"'):
                    rec["name"] = tk[2:-1]
            ypr.append(rec)
    return ypr

def circular_delta(a, b):
    d = b - a
    while d > 180: d -= 360
    while d < -180: d += 360
    return d

def median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0: return None
    if n % 2: return s[n//2]
    return 0.5*(s[n//2-1]+s[n//2])

def mad(xs, med):
    return median([abs(x - med) for x in xs]) if med is not None else None

def list_images(frames: Path):
    exts = {".jpg",".jpeg",".png",".tif",".tiff"}
    xs = [p.resolve() for p in frames.iterdir() if p.suffix.lower() in exts]
    return sorted(xs)

def auto_canvas_from_pto(pto_in: Path, target_w: int, proj_code: int, crop_mode: str, out_pto: Path):
    """
    先 --canvas=AUTO 估 w/h，再按比例縮放到 target_w，避免 Wx0 / 畫布爆大。
    proj_code: 0 Rectilinear, 1 Cylindrical, 2 Equirectangular
    """
    tmp_auto = pto_in.with_suffix(".auto.pto")
    run(["pano_modify","--projection",str(proj_code),
         "--fov=AUTO","--canvas=AUTO","--crop", ("AUTO" if crop_mode!="NONE" else "NONE"),
         "-o", str(tmp_auto), str(pto_in)])
    w, h = None, None
    for line in tmp_auto.read_text(encoding="utf-8",errors="ignore").splitlines():
        if line.startswith("p "):
            for tk in line.split():
                if tk.startswith("w"): w = int(float(tk[1:]))
                if tk.startswith("h"): h = int(float(tk[1:]))
            break
    if not w or not h:
        w, h = target_w, max(512, target_w//2 if proj_code==2 else target_w//3)
    target_h = max(2, round(h * (target_w / w)))
    run(["pano_modify","--projection",str(proj_code),
         "--fov=AUTO","--canvas",f"{target_w}x{target_h}",
         "--crop", ("AUTO" if crop_mode!="NONE" else "NONE"),
         "-o", str(out_pto), str(tmp_auto)])
    return target_w, target_h

def nona_warp(pto: Path, out_prefix: Path):
    run(["nona","-o",str(out_prefix),str(pto)])

def measure_warped_aspect(warp_dir: Path, prefix: str):
    files = sorted(warp_dir.glob(f"{prefix}_warped*.tif"))
    return files

def longest_stable_span(ypr, yaw_sigma, pr_sigma, min_dyaw, min_dpr, aspect_penalty_idx=None):
    n = len(ypr)
    if n < 2: return (0, n-1)
    dyaw = [circular_delta(ypr[i]["y"], ypr[i+1]["y"]) for i in range(n-1)]
    dpitch = [abs((ypr[i+1]["p"] or 0)-(ypr[i]["p"] or 0)) for i in range(n-1)]
    droll  = [abs((ypr[i+1]["r"] or 0)-(ypr[i]["r"] or 0)) for i in range(n-1)]

    m_y = median(dyaw); s_y = mad(dyaw, m_y) or 1e-6
    m_p = median(dpitch); s_p = mad(dpitch, m_p) or 1e-6
    m_r = median(droll);  s_r = mad(droll,  m_r) or 1e-6

    thr_y = abs(m_y) + yaw_sigma * s_y
    thr_p = (m_p) + pr_sigma * s_p
    thr_r = (m_r) + pr_sigma * s_r

    ok = []
    for i in range(n-1):
        cond = (abs(dyaw[i]) <= max(thr_y, min_dyaw)) and \
               (dpitch[i] <= max(thr_p, min_dpr)) and \
               (droll[i]  <= max(thr_r, min_dpr))
        if aspect_penalty_idx and i in aspect_penalty_idx:
            cond = cond and (abs(dyaw[i]) <= max(thr_y*0.8, min_dyaw))
        ok.append(cond)

    best = (0, -1)
    cur_start = 0
    while cur_start < n:
        cur_end = cur_start
        while cur_end+1 < n and ok[cur_end]:
            cur_end += 1
        if cur_end - cur_start > best[1] - best[0]:
            best = (cur_start, cur_end)
        cur_start = max(cur_end+1, cur_start+1)

    if best[1] < best[0]:
        return (0, n-1)
    return best

def subset_pto(pto_in: Path, keep_range, imgs_all: list, out_pto: Path):
    i0, i1 = keep_range
    keep_files = [str(imgs_all[i]) for i in range(i0, i1+1)]
    run(["pto_gen","-o",str(out_pto)] + keep_files)

def read_panorama_hfov(pto_path: Path) -> float | None:
    try:
        for line in pto_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("p "):
                for tk in line.split():
                    if tk.startswith("v"):
                        return float(tk[1:])
                break
    except:
        pass
    return None

def filter_usable_warps(warp_files: list[str]) -> list[str]:
    try:
        from PIL import Image
        import numpy as np
    except Exception:
        return warp_files

    usable = []
    for f in warp_files:
        try:
            with Image.open(f) as im:
                bands = im.getbands()
                if "A" in bands:
                    alpha = im.getchannel("A")
                    w, h = alpha.size
                    step_x = max(1, w // 64)
                    step_y = max(1, h // 64)
                    alpha_small = alpha.resize((max(1, w // step_x), max(1, h // step_y)))
                    arr = np.array(alpha_small)
                    if arr.any():
                        usable.append(f)
                else:
                    usable.append(f)
        except Exception:
            usable.append(f)
    return usable

def cp_graph_and_connectivity(pto_path: Path, n_images: int):
    """從 PTO 控制點行建立無向圖；回傳 (is_all_connected, has_loop, components)"""
    adj = [set() for _ in range(n_images)]
    for line in pto_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("c "):
            parts = line.split()
            n = None; N = None
            for tk in parts:
                if tk.startswith("n"):
                    try: n = int(tk[1:])
                    except: pass
                elif tk.startswith("N"):
                    try: N = int(tk[1:])
                    except: pass
            if n is not None and N is not None and 0 <= n < n_images and 0 <= N < n_images:
                adj[n].add(N); adj[N].add(n)

    seen = set()
    comps = []
    for i in range(n_images):
        if i in seen: continue
        stack=[i]; comp=set()
        while stack:
            u=stack.pop()
            if u in seen: continue
            seen.add(u); comp.add(u)
            stack.extend(v for v in adj[u] if v not in seen)
        comps.append(comp)

    is_all_connected = (len(comps) == 1)
    has_loop = False
    if n_images >= 2 and is_all_connected:
        has_loop = ((0 in comps[0]) and ((n_images-1) in comps[0]))
    return is_all_connected, has_loop, comps

# ------------------------- 主流程 -------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames_dir", required=True)
    ap.add_argument("--preset", required=True)
    ap.add_argument("--out_prefix", required=True)
    ap.add_argument("--work_dir", required=True)
    ap.add_argument("--hugin_bin", default="")
    # DETECT 相關可調參
    ap.add_argument("--preview_width", type=int, default=2000)
    ap.add_argument("--yaw_sigma", type=float, default=6.0)
    ap.add_argument("--pr_sigma", type=float, default=6.0)
    ap.add_argument("--aspect_sigma", type=float, default=4.0)
    ap.add_argument("--min_dyaw", type=float, default=0.5)
    ap.add_argument("--min_dpr", type=float, default=0.2)
    args = ap.parse_args()

    if args.hugin_bin:
        os.environ["PATH"] = args.hugin_bin + os.pathsep + os.environ.get("PATH","")
        print(f"[INFO] Prepend Hugin bin: {args.hugin_bin}")

    frames = Path(args.frames_dir).resolve()
    work = Path(args.work_dir).resolve()
    preset_path = Path(args.preset).resolve()

    if not frames.exists():
        print(f"[ERROR] frames_dir not found: {frames}")
        sys.exit(1)
    if not preset_path.exists():
        print(f"[ERROR] preset not found: {preset_path}")
        sys.exit(1)

    # 讀 preset
    cfg = configparser.ConfigParser()
    cfg.read(preset_path, encoding="utf-8")

    # 暫存清理
    keep_temp = cfg.getboolean("temp","keep_temp",fallback=False)
    if work.exists() and not keep_temp:
        print(f"[CLEAN] Removing {work}")
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    # OMP 執行緒
    nona_threads = cfg.get("nona","threads",fallback="auto").strip()
    if nona_threads and nona_threads.lower()!="auto":
        os.environ["OMP_NUM_THREADS"] = nona_threads
        print(f"[INFO] OMP_NUM_THREADS={nona_threads}")

    # 投影/畫布設定
    proj_name = cfg.get("Panorama","output_projection",fallback="cylindrical").strip().lower()
    proj_map = {"rectilinear":0,"cylindrical":1,"cyl":1,"equirectangular":2,"eqr":2}
    proj_code = proj_map.get(proj_name,1)
    out_w = cfg.getint("Panorama","output_width",fallback=6000)
    crop_mode = cfg.get("Panorama","crop",fallback="AUTO").strip().upper()
    final_w = cfg.get("Panorama","final_width",fallback="").strip()
    final_h = cfg.get("Panorama","final_height",fallback="").strip()

    imgs_all = list_images(frames)
    if not imgs_all:
        print("[ERROR] No input frames found")
        sys.exit(1)

    # second_pass / cpclean 門檻
    second_pass = cfg.get("cpfind","second_pass",fallback="none").strip().lower()
    maxdist_strict = cfg.get("cpclean","max_distance",fallback="1.2").strip()
    maxdist_relax  = cfg.get("cpclean","max_distance_when_disconnected",fallback=maxdist_strict).strip()

    # ---------------- PASS1：全段 PTO ----------------
    pto_all = work/"pass1_all.pto"
    run(["pto_gen","-o",str(pto_all)] + [str(x) for x in imgs_all])

    init_fov = cfg.get("temp","init_fov",fallback="").strip()
    if init_fov:
        try:
            float(init_fov)
            run(["pto_var","--set",f"v={init_fov}","-o",str(pto_all),str(pto_all)], check=False)
        except: pass

    # cpfind（優先相鄰）
    cpf = ["cpfind"]
    if cfg.getboolean("cpfind","linearmatch",fallback=True):
        cpf += ["--linearmatch", "--linearmatchlen", cfg.get("cpfind","linearmatchlen",fallback="1")]
    elif cfg.getboolean("cpfind","prealigned",fallback=False):
        cpf += ["--prealigned"]
    elif cfg.getboolean("cpfind","allpairs",fallback=False):
        cpf += ["--allpairs"]
    else:
        cpf += ["--linearmatch","--linearmatchlen","1"]

    ransacmode = cfg.get("cpfind","ransacmode",fallback="rpy")
    ransacdist = cfg.get("cpfind","ransacdist",fallback="30")
    cpf += ["--ransacmode", ransacmode, "--ransacdist", str(ransacdist)]
    if cfg.getboolean("cpfind","fullscale",fallback=True):
        cpf += ["--fullscale"]
    if cfg.has_option("cpfind","minmatches"):
        cpf += ["--minmatches", cfg.get("cpfind","minmatches")]
    if cfg.getboolean("cpfind","celeste",fallback=False):
        cpf += ["--celeste"]
    for k,flag in (("sieve1width","--sieve1width"),
                   ("sieve1height","--sieve1height"),
                   ("sieve1size","--sieve1size"),
                   ("sieve2width","--sieve2width"),
                   ("sieve2height","--sieve2height"),
                   ("sieve2size","--sieve2size")):
        if cfg.has_option("cpfind",k) and cfg.get("cpfind",k).strip():
            cpf += [flag, cfg.get("cpfind",k).strip()]
    run(cpf + ["-o",str(pto_all),str(pto_all)])

    # cpclean（嚴）
    cpc = ["cpclean","-o",str(pto_all),str(pto_all),"--max-distance", maxdist_strict]
    run(cpc)

    # 檢查連通性，不連通才啟用第二輪補鍊 + 放寬清理
    is_conn, has_loop, comps = cp_graph_and_connectivity(pto_all, n_images=len(imgs_all))
    print(f"[CHECK PASS1] connected={is_conn}, loop={has_loop}, components={len(comps)}")

    if not is_conn and second_pass in ("local_allpairs","prealigned","allpairs"):
        print(f"[INFO] PASS1 disconnected → second-pass cpfind: {second_pass}")
        cpf2 = ["cpfind"]
        if second_pass == "prealigned":
            cpf2 += ["--prealigned","--allpairs"]
        elif second_pass in ("local_allpairs","allpairs"):
            # 簡化：直接 allpairs；若要更精細可只對斷口附近開窗
            cpf2 += ["--allpairs"]
        cpf2 += ["--ransacmode", ransacmode, "--ransacdist", str(ransacdist)]
        if cfg.getboolean("cpfind","fullscale",fallback=True):
            cpf2 += ["--fullscale"]
        if cfg.has_option("cpfind","minmatches"):
            cpf2 += ["--minmatches", cfg.get("cpfind","minmatches")]
        if cfg.getboolean("cpfind","celeste",fallback=False):
            cpf2 += ["--celeste"]
        run(cpf2 + ["-o",str(pto_all),str(pto_all)])

        # 放寬門檻再清一次
        cpc_relax = ["cpclean","-o",str(pto_all),str(pto_all),"--max-distance", maxdist_relax]
        run(cpc_relax)

        # 再檢查一次
        is_conn, has_loop, comps = cp_graph_and_connectivity(pto_all, n_images=len(imgs_all))
        print(f"[RECHECK PASS1] connected={is_conn}, loop={has_loop}, components={len(comps)}")

    # 純旋轉鎖定 + 初步優化
    run(["pto_var","--opt","y,p,r","-o",str(pto_all),str(pto_all)])
    opt_flags = cfg.get("optimize","use_autooptimiser_flags",fallback="-a -l").split()
    run(["autooptimiser"] + opt_flags + ["-o",str(pto_all),str(pto_all)], quiet=True)

    # 預覽
    pto_preview = work/"pass1_preview.pto"
    auto_canvas_from_pto(pto_all, args.preview_width, proj_code, crop_mode, pto_preview)
    nona_warp(pto_preview, work/"preview_warp")

    # 找最長穩定子段
    ypr = read_pto_ypr(pto_all)
    warped_files = measure_warped_aspect(work, "preview_warp")
    aspect_penalty_idx = set()
    i0,i1 = longest_stable_span(ypr, args.yaw_sigma, args.pr_sigma,
                                args.min_dyaw, args.min_dpr, aspect_penalty_idx)
    print(f"[DETECT] keep span = {i0} .. {i1}  ({Path(ypr[i0]['name']).name} .. {Path(ypr[i1]['name']).name})")

    # ---------------- PASS2：子段重建 ----------------
    pto_pass2 = work/"pass2_subset.pto"
    subset_pto(pto_all, (i0,i1), imgs_all, pto_pass2)

    # 子段相鄰配對
    run(cpf + ["-o",str(pto_pass2),str(pto_pass2)])
    # 嚴清理
    cpc2 = ["cpclean","-o",str(pto_pass2),str(pto_pass2),"--max-distance", maxdist_strict]
    run(cpc2)

    # PASS2 也檢查一次，通常已連通；不連通才補鍊
    is_conn2, has_loop2, comps2 = cp_graph_and_connectivity(pto_pass2, n_images=(i1-i0+1))
    print(f"[CHECK PASS2] connected={is_conn2}, loop={has_loop2}, components={len(comps2)}")
    if not is_conn2 and second_pass in ("local_allpairs","prealigned","allpairs"):
        print(f"[INFO] PASS2 disconnected → second-pass cpfind: {second_pass}")
        cpf2 = ["cpfind"]
        if second_pass == "prealigned":
            cpf2 += ["--prealigned","--allpairs"]
        else:
            cpf2 += ["--allpairs"]
        cpf2 += ["--ransacmode", ransacmode, "--ransacdist", str(ransacdist)]
        if cfg.getboolean("cpfind","fullscale",fallback=True):
            cpf2 += ["--fullscale"]
        if cfg.has_option("cpfind","minmatches"):
            cpf2 += ["--minmatches", cfg.get("cpfind","minmatches")]
        if cfg.getboolean("cpfind","celeste",fallback=False):
            cpf2 += ["--celeste"]
        run(cpf2 + ["-o",str(pto_pass2),str(pto_pass2)])

        # 放寬門檻再清一次
        cpc2_relax = ["cpclean","-o",str(pto_pass2),str(pto_pass2),"--max-distance", maxdist_relax]
        run(cpc2_relax)

        is_conn2, has_loop2, comps2 = cp_graph_and_connectivity(pto_pass2, n_images=(i1-i0+1))
        print(f"[RECHECK PASS2] connected={is_conn2}, loop={has_loop2}, components={len(comps2)}")

    # 鎖定純旋轉 + 優化（子段）
    run(["pto_var","--opt","y,p,r","-o",str(pto_pass2),str(pto_pass2)])
    run(["autooptimiser"] + opt_flags + ["-o",str(pto_pass2),str(pto_pass2)], quiet=True)

    # 最終畫布
    final_pto = work/"final.pto"
    if final_w and final_h:
        run(["pano_modify","--projection",str(proj_code),
             "--fov=AUTO","--canvas",f"{final_w}x{final_h}",
             "--crop", ("AUTO" if crop_mode!="NONE" else "NONE"),
             "-o", str(final_pto), str(pto_pass2)])
        target_w, target_h = int(final_w), int(final_h)
    else:
        target_w, target_h = auto_canvas_from_pto(pto_pass2, out_w, proj_code, crop_mode, final_pto)

    # 變形
    warp_prefix = work/f"{args.out_prefix}_warped"
    nona_warp(final_pto, warp_prefix)

    # 融合（enblend）
    tifs_all = sorted([str(p) for p in work.glob(f"{args.out_prefix}_warped*.tif")])
    if not tifs_all:
        print("[ERROR] No warped TIFFs for blending")
        sys.exit(1)

    tifs = filter_usable_warps(tifs_all)
    if not tifs:
        print("[ERROR] All warped images appear empty after filtering")
        sys.exit(1)
    if len(tifs) < len(tifs_all):
        print(f"[INFO] Filtered empty warped tiles: {len(tifs_all)-len(tifs)} removed, {len(tifs)} kept")

    out_tif = f"{args.out_prefix}.tif"
    enb = ["enblend"]

    hfov = read_panorama_hfov(final_pto)
    proj_is_cyl = (proj_code == 1)
    proj_is_eqr = (proj_code == 2)
    wrap_cfg = cfg.get("stitch","wrap",fallback="").strip().lower()
    use_wrap = False
    wrap_arg = ""

    if hfov is not None and hfov >= 350:
        if proj_is_cyl and wrap_cfg in ("horizontal","both"):
            use_wrap = True
            wrap_arg = "horizontal"
        elif proj_is_eqr and wrap_cfg == "both":
            use_wrap = True
            wrap_arg = "both"

    if use_wrap:
        enb += [f"--wrap={wrap_arg}"]
    else:
        print("[INFO] wrap disabled (HFOV < 350° or preset doesn’t require it)")

    levels = cfg.get("stitch","levels",fallback="auto").strip()
    if levels: enb += ["--levels",levels]
    depth = cfg.get("stitch","depth",fallback="16").strip()
    if depth: enb += ["--depth",depth]
    comp = cfg.get("stitch","compression",fallback="lzw").strip()
    if comp: enb += ["--compression",comp]
    enb += ["-o",out_tif] + tifs
    run(enb)
    print(f"[DONE] {out_tif}  (canvas {target_w}x{target_h})")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("[FAILED]", e)
        sys.exit(1)
