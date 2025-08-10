# -*- coding: utf-8 -*-
import os, cv2, argparse, numpy as np
def ensure_dir(p): os.makedirs(p, exist_ok=True)
def magnitude_of_flow(prev_gray, gray):
    flow = cv2.calcOpticalFlowFarneback(prev_gray, gray, None, 0.5, 3, 21, 3, 5, 1.2, 0)
    mag, _ = cv2.cartToPolar(flow[...,0], flow[...,1]); return np.median(mag)
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video"); ap.add_argument("--out", default="frames")
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--flow-thresh", type=float, default=None)
    ap.add_argument("--min-interval", type=int, default=3)
    a = ap.parse_args()
    cap = cv2.VideoCapture(a.video)
    if not cap.isOpened(): raise SystemExit("無法開啟影片")
    ensure_dir(a.out); idx=saved=0; last_keep=-10**9; prev=None
    while True:
        ret, frame = cap.read()
        if not ret: break
        idx += 1
        if idx % a.step != 0: continue
        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        keep = True
        if a.flow_thresh is not None and prev is not None:
            if idx - last_keep < a.min_interval: keep = False
            else:
                if magnitude_of_flow(prev, g) < a.flow_thresh: keep = False
        if keep:
            saved += 1; last_keep = idx
            cv2.imwrite(os.path.join(a.out, f"{saved:05d}.jpg"), frame)
        prev = g
    cap.release(); print(f"完成：輸出 {saved} 張到 {a.out}/")
if __name__ == "__main__": main()
