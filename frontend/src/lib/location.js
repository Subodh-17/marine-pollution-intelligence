// The backend withholds every map-based value (area in km², coordinates, drift, age) when the
// file has no usable map position, and marks the result with this drift status.
export const isLocationUnknown = (investigation) => investigation?.drift?.drift_status === 'LOCATION_UNKNOWN'

export const LOCATION_UNKNOWN_TEXT =
  'Location unknown: this file has no usable map position, so area in km², coordinates, drift and age are not given. ' +
  'Upload a GeoTIFF in latitude/longitude (EPSG:4326) or UTM (WGS 84) to get them.'
