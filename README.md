# Pure Rotation Panorama Stitching Project

## 專案簡介
本專案的目的是在已知 **拍攝條件為原地水平旋轉**（攝影機大致固定位置，以等速旋轉拍攝）的前提下，  
利用 Hugin 工具鏈與額外的檢測流程，減少室內低紋理環境下的拼接錯位問題，提升輸出全景圖的穩定性。

## 核心流程
1. **輸入假設**  
   - 攝影機進行水平旋轉拍攝，允許少量 pitch / roll 變化，但應避免大幅跳動。
   - 影格拍攝順序固定，相鄰影格間的視差主要來自穩定的 yaw 變化。

2. **前處理**  
   - 將拍攝影格存放在 `frames/` 資料夾（支援 JPG / PNG）。
   - 由批次檔 (`stitch_pure_rotation.bat`) 讀取設定檔（preset.ini）與影格，生成初始 `.pto` 專案檔。

3. **控制點生成與清理**  
   - 使用 `cpfind` 僅配對相鄰或近鄰影格（降低跨段錯配風險）。
   - `cpclean` 清理統計上異常的控制點。

4. **姿態檢查與截斷**  
   - 由 `detect_rotation_segments_v3.py` 分析 `.pto` 內每張影格的 yaw / pitch / roll 變化。
   - 偵測出異常變化（如 yaw 跳躍、pitch/roll 突變）。
   - 尋找 **最長連續正常影格區段**，只保留該區段繼續拼接（可砍頭尾，也可能砍中段兩邊）。

5. **幾何優化**  
   - 鎖定純旋轉參數（y,p,r,v），利用 `autooptimiser` 進行幾何校正與水平拉直。

6. **輸出解析度與變形**  
   - `pano_modify` 根據目標寬度計算高度，固定投影方式（通常 Cylindrical）。
   - 使用 `nona` 輸出 warped 影格。
   - 透過 `enblend` 進行最終影像融合。

## 輸出檔案
- `pano_indoor_pass1.pto`：初始拼接專案（含控制點與優化參數）。
- `outlier_report.json`：異常偵測結果與保留影格範圍。
- `pano_indoor.pto`：裁切後的最終拼接專案檔。
- `pano_indoor_warped*.tif`：變形後的中間檔。
- `pano_indoor.tif`：最終全景輸出。

## 注意事項
- 若輸出畫布尺寸異常巨大，可能是 FOV 或控制點計算錯誤造成。
- 可依場景調整 `detect_rotation_segments_v3.py` 的門檻參數（yaw_sigma、pr_sigma 等）。
- 項目設計上盡量將邏輯集中於 Python 腳本，以便將來直接改為 Linux shell 環境執行。

## 主要檔案
- `stitch_pure_rotation.bat`：主批次流程控制。
- `hugin_lowtexture_indoor.preset.ini`：室內低紋理拼接參數。
- `detect_rotation_segments_v3.py`：旋轉檢測與異常區段裁切邏輯。

## 本次穩定度（Robustness）強化重點

> 本專案利用「拍攝為**原地水平純旋轉**」的假設，先在幾何與配對策略上**減少自由度**，再用「姿態異常偵測 + 最長穩定區段」把風險段落排除，最後才做高品質輸出。

1. **相鄰/近鄰配對（cpfind --linearmatch）**  
   - 避免跨段錯配（室內低紋理易發生）。  
   - 預設 `linearmatch=true, linearmatchlen=1`（需要更穩可改 2）。

2. **純旋轉鎖定（pto_var --opt y,p,r）**  
   - 優化僅限旋轉（yaw/pitch/roll），必要時可開放 `v`（視角）微調。  
   - 可選將第 0 張鎖為錨點（y0=p0=r0=0）。

3. **RANSAC 使用 rpy 模式 + 嚴一點的距離門檻**  
   - `ransacmode=rpy`、`ransacdist=25～35`，比 `auto` 更穩。  

4. **cpclean 偏嚴（--max-distance ≈ 1.2–1.5）**  
   - 先清掉不可信控制點，再交給優化；若斷鏈再放寬。  

5. **偵測 + 截斷：找出最長連續穩定區段**  
   - 以 PTO 估計的 Δyaw/Δpitch/Δroll + 低寬 warped 圖之「長寬比異常」雙重檢測。  
   - 自動只保留「最長穩定子段」進行 PASS2（可能砍頭尾或中段兩邊）。

6. **投影與包裹（wrap）**  
   - 室內、只需水平帶 → `Cylindrical + wrap=horizontal`。  
   - 若完整 360×180 → 再改 `Equirectangular + wrap=both`。

7. **畫布策略**  
   - 先用 `--canvas=AUTO` 取得合理 w/h，再依目標寬度縮放高度，避免畫布爆大。  

8. **FOV 初始化**  
   - 只在 **缺 EXIF/FOV** 時才用 `init_fov`；避免覆蓋正確 EXIF。

---

## 典型使用方式

```bash
python stitch_pure_rotation.py --frames_dir frames --preset close_loop.preset.ini --out_prefix pano_indoor --work_dir ./.temp_work --hugin_bin "C:\Program Files\Hugin\bin"
```