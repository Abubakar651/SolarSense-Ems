"""
Unit Tests for SolarSense EMS CCTV Panel Monitor
=================================================
Validates:
1. CCTVPanelMonitor initialization and model reloading.
2. PIL image defect prediction dictionary schema & probability bounds.
3. OpenCV frame processing and HUD banner annotation.
4. Missing checkpoint error handling.
"""

from pathlib import Path
import numpy as np
import pytest
from PIL import Image

torch = pytest.importorskip("torch")
cv2 = pytest.importorskip("cv2")

from src.vision.cctv_panel_monitor import CCTVPanelMonitor, DERATE_COEFFICIENTS
from src.vision.train_classifier import DEFAULT_CHECKPOINT_PATH


@pytest.fixture(scope="module")
def monitor():
    if not DEFAULT_CHECKPOINT_PATH.exists():
        pytest.skip(f"Model checkpoint not found at {DEFAULT_CHECKPOINT_PATH}")
    return CCTVPanelMonitor(checkpoint_path=DEFAULT_CHECKPOINT_PATH)


def test_monitor_initialization(monitor):
    assert monitor.model is not None
    assert len(monitor.class_to_idx) == 5
    assert "clean" in monitor.class_to_idx
    assert "dusty" in monitor.class_to_idx


def test_predict_synthetic_pil_image(monitor):
    img = Image.new("RGB", (260, 260), (128, 128, 128))
    diag = monitor.predict_pil_image(img, use_tta=True)

    assert "condition" in diag
    assert diag["condition"] in monitor.class_to_idx
    assert 0.0 <= diag["confidence"] <= 1.0
    assert isinstance(diag["requires_cleaning"], bool)
    assert diag["severity"] in {"NONE", "MEDIUM", "HIGH", "CRITICAL", "EMERGENCY"}
    assert 0.0 <= diag["estimated_derate_pr"] <= 1.0
    assert len(diag["all_probabilities"]) == 5


def test_process_frame_overlay(monitor):
    frame = np.full((480, 640, 3), 128, dtype=np.uint8)
    diag, annotated = monitor.process_frame(frame, draw_overlay=True)

    assert annotated.shape == (480, 640, 3)
    assert isinstance(diag, dict)
    assert diag["condition"] in monitor.class_to_idx


def test_missing_checkpoint_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        CCTVPanelMonitor(checkpoint_path=tmp_path / "non_existent.pth")


def test_process_source_directory(monitor, tmp_path: Path):
    # Create two synthetic dummy test images in temporary directory
    img_dir = tmp_path / "test_panels"
    img_dir.mkdir()
    img1 = Image.new("RGB", (100, 100), (200, 200, 200))
    img2 = Image.new("RGB", (100, 100), (50, 50, 50))
    img1.save(img_dir / "panel_01.jpg")
    img2.save(img_dir / "panel_02.png")

    results = monitor.process_source(source=str(img_dir), max_frames=2, save_alerts=False)
    assert len(results) == 2
    assert "condition" in results[0]
    assert "confidence" in results[0]
    assert results[0]["condition"] in monitor.class_to_idx


def test_predict_uses_horizontal_only_tta(monitor, monkeypatch):
    flip_dims: list[tuple[int, ...]] = []
    orig_flip = torch.flip

    def spy_flip(tensor, dims):
        flip_dims.append(tuple(dims))
        return orig_flip(tensor, dims)

    monkeypatch.setattr(torch, "flip", spy_flip)
    img = Image.new("RGB", (260, 260), (90, 90, 90))
    diag = monitor.predict_pil_image(img, use_tta=True, auto_roi=False)
    assert flip_dims == [(3,)]  # Horizontal flip only — never vertical (2,) or 180-deg.
    assert "is_ood" in diag and "entropy" in diag


def test_ood_rejection_on_blank_and_noise_frames(monitor):
    ood_samples = [
        Image.new("RGB", (640, 480), (128, 128, 128)),
        Image.new("RGB", (640, 480), (135, 206, 235)),
        Image.fromarray(np.random.RandomState(42).randint(0, 255, (480, 640, 3), dtype=np.uint8)),
    ]
    for img in ood_samples:
        diag = monitor.predict_pil_image(img, use_tta=True, auto_roi=True)
        assert diag["is_ood"] is True
        assert diag["severity"] == "NONE"
        assert diag["estimated_derate_pr"] == 0.0
        assert diag["requires_cleaning"] is False


def test_roi_detector_trims_wide_sky_and_preserves_square_images():
    from src.vision.roi_detector import detect_panel_roi

    # Square close-up must remain untouched
    sq = Image.new("RGB", (260, 260), (40, 50, 70))
    out_sq, meta_sq = detect_panel_roi(sq)
    assert meta_sq["roi_applied"] is False
    assert out_sq.size == (260, 260)

    # Wide-angle 16:9 frame with bright sky band (top 30%) and dark PV array below
    arr = np.full((480, 848, 3), 235, dtype=np.uint8)
    arr[150:440, 60:790] = (35, 45, 70)
    wide = Image.fromarray(arr)
    out_wide, meta_wide = detect_panel_roi(wide)
    assert meta_wide["roi_applied"] is True
    assert out_wide.height < wide.height


def test_cosine_gated_rbf_avoids_clean_collapse_on_ood_embedding():
    from src.vision.train_classifier import StreamCosineRBFHead

    head = StreamCosineRBFHead(c_dim=4, num_classes=3, max_sv=16)
    with torch.no_grad():
        head.sv.zero_()
        head.sv[0, :4] = torch.tensor([1.0, 0.0, 0.0, 0.0])
        head.sv[0] = head.sv[0] / head.sv[0].norm()
        head.gamma.fill_(1.0)
        head.svm_weight.fill_(0.5)
        head.ovo_bias.copy_(torch.tensor([10.0, 10.0, 0.0]))
        head.linear.weight.zero_()
        head.linear.bias.copy_(torch.tensor([0.0, 2.0, 0.0]))  # Linear favors class 1

    # Orthogonal OOD embedding (max_cos == 0.0) must bypass RBF ovo_bias completely.
    raw = torch.zeros(1, 12)
    raw[0, 1] = 10.0
    probs, max_cos = head.forward_probs_with_ood(raw)
    assert max_cos.item() <= 0.32
    assert probs[0].argmax().item() == 1


def test_station_cctv_video_detects_dusty_not_clean(monitor):
    video_path = Path("frontend/public/media/station-panels-cctv.mp4")
    if not video_path.exists():
        pytest.skip("Station CCTV demo video not found")
    cap = cv2.VideoCapture(str(video_path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    dusty_hits = 0
    sampled = 0
    try:
        for fi in np.linspace(0, total - 1, 5, dtype=int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(fi))
            ok, frame = cap.read()
            if not ok:
                continue
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            diag = monitor.predict_pil_image(Image.fromarray(rgb), use_tta=True, auto_roi=True)
            sampled += 1
            if diag["condition"] == "dusty":
                dusty_hits += 1
    finally:
        cap.release()
    assert sampled == 5
    assert dusty_hits >= 4, f"Expected >=4/5 dusty frames on station CCTV, got {dusty_hits}/{sampled}"


def test_layer1_temporal_smoother_ema_hysteresis_and_roi_lock():
    from src.vision.soiling_fusion import StreamTemporalSmoother

    sm = StreamTemporalSmoother(alpha=0.25, hysteresis_margin=0.06)
    s1 = sm.update(
        "cam-1",
        {"clean": 0.25, "dusty": 0.65, "bird_drop": 0.05, "electrical_damage": 0.03, "physical_damage": 0.02},
        roi_box=(0.0, 0.16, 1.0, 1.0),
        roi_applied=True,
    )
    assert s1.condition == "dusty"
    assert s1.frames_smoothed == 1
    assert s1.locked_roi_box == (0.0, 0.16, 1.0, 1.0)

    # Single noisy frame flipping slightly toward clean must NOT flip verdict due to EMA + hysteresis
    s2 = sm.update(
        "cam-1",
        {"clean": 0.55, "dusty": 0.35, "bird_drop": 0.05, "electrical_damage": 0.03, "physical_damage": 0.02},
        roi_box=(0.0, 0.30, 1.0, 1.0),
        roi_applied=True,
    )
    assert s2.condition == "dusty"
    assert s2.frames_smoothed == 2
    assert s2.locked_roi_box == (0.0, 0.16, 1.0, 1.0)  # Locked ROI never drifts
    assert 0.50 < s2.probabilities["dusty"] < 0.65


def test_layer2_corridor_exclusion_reduces_false_bird_drop_on_station_cctv(monitor):
    from src.vision.roi_detector import (
        STATION_904A_EXCLUSION_POLYGONS,
        STATION_904A_LOCKED_ROI,
        STATION_904A_PANEL_POLYGONS,
    )

    video_path = Path("frontend/public/media/station-panels-cctv.mp4")
    if not video_path.exists():
        pytest.skip("Station CCTV demo video not found")
    cap = cv2.VideoCapture(str(video_path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    bird_base, bird_masked, ood_masked = [], [], 0
    try:
        for fi in np.linspace(0, total - 1, 6, dtype=int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(fi))
            ok, frame = cap.read()
            if not ok:
                continue
            pil = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            base = monitor.predict_pil_image(pil, use_tta=True, auto_roi=True)
            masked = monitor.predict_pil_image(
                pil,
                use_tta=True,
                roi_box=STATION_904A_LOCKED_ROI,
                exclusion_polygons=STATION_904A_EXCLUSION_POLYGONS,
                panel_polygons=STATION_904A_PANEL_POLYGONS,
            )
            assert masked["mask_applied"] is True
            bird_base.append(base["all_probabilities"]["bird_drop"])
            bird_masked.append(masked["all_probabilities"]["bird_drop"])
            ood_masked += int(masked["is_ood"])
    finally:
        cap.release()

    assert ood_masked == 0
    assert float(np.mean(bird_masked)) < float(np.mean(bird_base))
    assert float(np.mean(bird_masked)) < 0.22


def test_layer3_electrical_pr_fusion_tiers_and_safety_overrides():
    from src.vision.soiling_fusion import ElectricalPRContext, fuse_visual_and_electrical, pr_loss_pct_from_curve

    assert pr_loss_pct_from_curve([0.82, 0.80, 0.795]) == pytest.approx(3.05, abs=0.05)

    # Light dust + healthy electrical PR -> calm LOW tier, NO wash alarm
    light = fuse_visual_and_electrical(
        "dusty",
        {"dusty": 0.50, "clean": 0.30, "bird_drop": 0.18, "electrical_damage": 0.01, "physical_damage": 0.01},
        pr_context=ElectricalPRContext(electrical_loss_pct=2.5, source="live"),
    )
    assert light.soiling_tier == "light_dust"
    assert light.severity == "LOW"
    assert light.requires_cleaning is False
    assert light.fusion_mode == "visual_plus_pr"

    # Sudden dust storm (high electrical PR loss) triggers wash even on moderate visual score
    storm = fuse_visual_and_electrical(
        "dusty",
        {"dusty": 0.48, "clean": 0.42, "bird_drop": 0.08, "electrical_damage": 0.01, "physical_damage": 0.01},
        pr_context=ElectricalPRContext(electrical_loss_pct=16.0, source="live"),
    )
    assert storm.soiling_tier == "heavy_dust"
    assert storm.severity == "HIGH"
    assert storm.requires_cleaning is True

    # Localized bird drop / physical damage safety overrides are NEVER suppressed by healthy PR
    bird = fuse_visual_and_electrical(
        "bird_drop",
        {"bird_drop": 0.65, "clean": 0.20, "dusty": 0.13, "electrical_damage": 0.01, "physical_damage": 0.01},
        pr_context=ElectricalPRContext(electrical_loss_pct=1.0, source="live"),
    )
    assert bird.soiling_tier == "spot_soiling"
    assert bird.severity == "HIGH"
    assert bird.requires_cleaning is True

    dmg = fuse_visual_and_electrical(
        "physical_damage",
        {"physical_damage": 0.60, "clean": 0.25, "dusty": 0.10, "bird_drop": 0.03, "electrical_damage": 0.02},
        pr_context=ElectricalPRContext(electrical_loss_pct=0.0, source="live"),
    )
    assert dmg.soiling_tier == "physical_damage"
    assert dmg.severity == "EMERGENCY"

    # OOD frame always suppressed
    ood = fuse_visual_and_electrical("physical_damage", {"physical_damage": 0.9}, is_ood=True)
    assert ood.soiling_tier == "uncertain"
    assert ood.severity == "NONE"
    assert ood.effective_derate_pr == 0.0
