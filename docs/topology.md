# Topology

AutoZuma Next separates original topology data from derived geometry.

## LevelTopology

`LevelTopology` is the raw decoded map asset:

- Level id.
- Frog pivot.
- Sparse control points.
- Treasure points.
- Special detection flags such as the dynamic-background `space` level.

It does not contain dense tracks or cumulative distances.

## LevelGeometry

`LevelGeometry` is derived from `LevelTopology`:

- One `TrackGeometry` for each source track.
- Dense interpolated points.
- Per-point cumulative distances along each track.
- Per-point visibility-region ids derived from source control-point flags.

Control-point flag `1` marks the segment ending at that control point as hidden.
The first segment leaving the last flagged point is visible again. This matches the
tunnel exits on all nine affected maps. Hidden segments use region `-1`. Visible sections use monotonically
increasing non-negative region ids. Vision projects balls only onto visible regions, and
strategy does not calculate adjacency, rollback, combo chains, or tail locks across an
occluded boundary.

This keeps asset parsing independent from geometric algorithms and allows later vision code to use the same geometry without reinterpreting JSON.

Ordinary levels use centripetal Catmull-Rom interpolation. The `space` level uses a uniform cubic spline with zero first derivatives at both endpoints. Its first segment spans most of the screen. Local Catmull-Rom tangents place the lower-left bend roughly a ball diameter above the observed centers. Fitting the derivatives across the whole curve keeps the original control points and places that bend near (94, 449) in a 640×480 client.
