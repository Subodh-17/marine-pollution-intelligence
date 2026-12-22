// Weather, drift and age belong to the moment the image was taken, so the backend withholds
// them when that is unknown, and marks the result with this drift status.
export const isTimeUnknown = (investigation) => investigation?.drift?.drift_status === 'TIME_UNKNOWN'

export const TIME_UNKNOWN_TEXT =
  'Image time unknown: the file does not say when it was taken, so weather, drift and age are not given. ' +
  'Upload it again and enter the date and time (UTC) when the image was taken.'

const SOURCES = { entered_by_user: 'entered by you', file: 'from the file', demo_scenario: 'demo scenario' }

export function formatImageTime(sat) {
  if (sat.observed_time === undefined) return 'Not recorded' // saved before image times were kept
  return sat.observed_time ? `${sat.observed_time.replace('T', ' ')} UTC (${SOURCES[sat.observed_time_source]})` : 'Unknown'
}
