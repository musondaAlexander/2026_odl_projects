// Recommendation serving: precomputed LightGCN lookups (sub-500ms).
//  - topNForProduct: item-to-item "Customers Also Bought" (cosine over LightGCN
//    item embeddings), per Linden et al. 2003-style precompute-and-cache.
//  - topNForUser: per-user personalised "Recommended for you" (ŷ = e_u · e_i).
// Both support an A/B flag: 'personalised' (LightGCN) vs 'baseline' (popularity).
import { fn, col, literal } from 'sequelize'
import { ItemSimilarity, OrderItem, Product, RecEvent, UserRecommendation } from '../models/index.js'

export async function topNForProduct(productId, n = 5, variant = 'personalised') {
  if (variant === 'baseline') return popularityTopN(n, productId)

  const sims = await ItemSimilarity.findAll({
    where: { productId },
    order: [['score', 'DESC'], ['rank', 'ASC']],
    limit: n,
  })
  if (sims.length === 0) return popularityTopN(n, productId) // cold-start fallback

  const ids = sims.map((s) => s.similarProductId)
  const products = await Product.findAll({ where: { id: ids } })
  const byId = Object.fromEntries(products.map((p) => [p.id, p]))
  return sims.map((s) => byId[s.similarProductId]).filter(Boolean)
}

// "Recommended for you" — per-user top-N from the precomputed LightGCN
// UserRecommendations table. Falls back to popularity for cold-start users
// (no recs yet) or when the 'baseline' A/B variant is requested.
export async function topNForUser(userId, n = 10, variant = 'personalised') {
  if (variant === 'baseline' || !userId) return popularityTopN(n)

  const recs = await UserRecommendation.findAll({
    where: { userId },
    order: [['score', 'DESC'], ['rank', 'ASC']],
    limit: n,
  })
  if (recs.length === 0) return popularityTopN(n) // cold-start fallback

  const ids = recs.map((r) => r.productId)
  const products = await Product.findAll({ where: { id: ids } })
  const byId = Object.fromEntries(products.map((p) => [p.id, p]))
  return recs.map((r) => byId[r.productId]).filter(Boolean)
}

// Popularity baseline = most-purchased products (excluding the seed product).
async function popularityTopN(n, excludeId) {
  const rows = await OrderItem.findAll({
    attributes: ['ProductId', [fn('SUM', col('quantity')), 'sold']],
    group: ['ProductId'],
    order: [[literal('sold'), 'DESC']],
    limit: n + 1,
  })
  const ids = rows.map((r) => r.ProductId).filter((id) => id !== excludeId).slice(0, n)
  if (ids.length === 0) {
    return Product.findAll({ order: [['createdAt', 'DESC']], limit: n })
  }
  // Re-order the fetched products to match the popularity ranking — Sequelize's
  // `where: { id: ids }` returns rows in primary-key order, not `ids` order.
  const products = await Product.findAll({ where: { id: ids } })
  const byId = Object.fromEntries(products.map((p) => [p.id, p]))
  return ids.map((id) => byId[id]).filter(Boolean)
}

export async function logImpressions(productId, recommended, variant, source = 'pdp') {
  await Promise.all(
    recommended.map((r) =>
      RecEvent.create({ productId, recommendedId: r.id, variant, source, clicked: false }),
    ),
  )
}
