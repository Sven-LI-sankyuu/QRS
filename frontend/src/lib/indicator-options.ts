import { msg } from './i18n'
export const options = {
  get MA() {
    return msg('review.movingAverage')
  },
  get EMA() {
    return msg('review.exponentialMovingAverage')
  },
  get BOLL() {
    return msg('review.bollingerBands')
  },
  get RSI() {
    return msg('review.relativeStrengthIndex')
  },
  get MACD() {
    return msg('review.movingAverageConvergenceDivergence')
  },
  get VOL() {
    return msg('review.volumeMovingAverage')
  },
  get factor() {
    return msg('review.publishedFactors')
  },
}
export const colors = ['#8b5cf6', '#0891b2', '#ec4899', '#64748b', '#c084fc', '#0284c7']
