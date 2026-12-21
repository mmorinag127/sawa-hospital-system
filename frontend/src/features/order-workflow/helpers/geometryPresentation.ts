import type { QuadReviewPayload, HeaderAxisReviewPayload, RowAxisReviewPayload } from "../../orders/workflowTypes";

export function geometryPresentation(
  quadReview: QuadReviewPayload | null, manualQuadMode: boolean, manualQuadPoints: number[][],
  headerAxisReview: HeaderAxisReviewPayload | null, headerAxisXs: number[],
  getHeaderAxisExpectedCount: () => number, rowAxisReview: RowAxisReviewPayload | null,
) {
  const quadImageSrc = quadReview?.image_png_base64 ? `data:image/png;base64,${quadReview.image_png_base64}` : "";

  const quadImageWidth = Number(quadReview?.image_size?.[0] || 2000);

  const quadImageHeight = Number(quadReview?.image_size?.[1] || 2800);

  const suggestedQuad = (
    (Array.isArray(quadReview?.suggested_quad_px) && quadReview?.suggested_quad_px?.length === 4)
      ? quadReview.suggested_quad_px
      : (Array.isArray(quadReview?.estimate?.refined_quad_px) ? quadReview?.estimate?.refined_quad_px : [])
  ) as number[][];

  const activeQuad = manualQuadMode ? manualQuadPoints : suggestedQuad;

  const quadPolylinePoints = Array.isArray(activeQuad)
    ? activeQuad.map((point) => `${Number(point?.[0] || 0)},${Number(point?.[1] || 0)}`).join(" ")
    : "";

  const headerAxisImageSrc = headerAxisReview?.image_png_base64 ? `data:image/png;base64,${headerAxisReview.image_png_base64}` : "";

  const headerAxisImageWidth = Number(headerAxisReview?.image_size?.[0] || 1400);

  const headerAxisImageHeight = Number(headerAxisReview?.image_size?.[1] || 360);

  const headerAxisCropX0 = Number(headerAxisReview?.crop_box?.[0] || 0);

  const headerAxisCropY0 = Number(headerAxisReview?.crop_box?.[1] || 0);

  const headerAxisYLevels = (Array.isArray(headerAxisReview?.y_levels) ? headerAxisReview?.y_levels : [])
    .map((value) => Number(value))
    .filter(Number.isFinite);

  const headerAxisDisplayYLevels = headerAxisYLevels.length
    ? headerAxisYLevels
    : [headerAxisCropY0 + headerAxisImageHeight * 0.35, headerAxisCropY0 + headerAxisImageHeight * 0.7];

  const headerAxisExpectedCount = getHeaderAxisExpectedCount();

  const headerAxisCountWarning = headerAxisExpectedCount > 0 && headerAxisXs.length !== headerAxisExpectedCount
    ? `ヘッダー縦軸の本数がテンプレート期待値と一致していません。期待 ${headerAxisExpectedCount} 本 / 現在 ${headerAxisXs.length} 本。`
    : "";

  const rowAxisImageSrc = rowAxisReview?.image_png_base64 ? `data:image/png;base64,${rowAxisReview.image_png_base64}` : "";

  const rowAxisImageWidth = Number(rowAxisReview?.image_size?.[0] || 1400);

  const rowAxisImageHeight = Number(rowAxisReview?.image_size?.[1] || 2200);

  const rowAxisQuality = rowAxisReview?.row_height_quality || null;

  const rowAxisWarning = rowAxisQuality?.manual_review_required
    ? `行の縦幅に外れ値があります。外れ値 ${rowAxisQuality.outlier_count ?? 0} 件 / 中央値 ${rowAxisQuality.median_height ?? "-"}px。行推定を手動確認してください。`
    : "";

  return {
    quadImageSrc, quadImageWidth, quadImageHeight, suggestedQuad, activeQuad, quadPolylinePoints,
    headerAxisImageSrc, headerAxisImageWidth, headerAxisImageHeight, headerAxisCropX0, headerAxisCropY0,
    headerAxisYLevels, headerAxisDisplayYLevels, headerAxisExpectedCount, headerAxisCountWarning,
    rowAxisImageSrc, rowAxisImageWidth, rowAxisImageHeight, rowAxisQuality, rowAxisWarning,
  };
}
