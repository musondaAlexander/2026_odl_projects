// Tests the LightGCN-backed recommendation serving layer on SQLite:
//  - per-user personalised recs read from the precomputed UserRecommendations table
//  - cold-start / 'baseline' variant fall back to popularity
//  - item-to-item "Customers Also Bought" reads from ItemSimilarities
import test from 'node:test'
import assert from 'node:assert'

process.env.DB_DIALECT = 'sqlite'
process.env.SQLITE_STORAGE = ':memory:'

const { sequelize, Product, Order, OrderItem, User, UserRecommendation, ItemSimilarity } =
  await import('../src/models/index.js')
const { topNForUser, topNForProduct } = await import('../src/services/recommendations.js')

await sequelize.sync({ force: true })

// Catalogue + a user.
const [a, b, c] = await Product.bulkCreate([
  { title: 'A', price: 10, stock: 5 },
  { title: 'B', price: 20, stock: 5 },
  { title: 'C', price: 30, stock: 5 },
])
const user = await User.create({ name: 'U', email: 'u@x.zm', passwordHash: 'x', role: 'customer' })

test('topNForUser serves precomputed LightGCN recs ordered by score', async () => {
  await UserRecommendation.bulkCreate([
    { userId: user.id, productId: c.id, score: 0.9, rank: 1 },
    { userId: user.id, productId: a.id, score: 0.7, rank: 2 },
  ])
  const recs = await topNForUser(user.id, 5, 'personalised')
  assert.deepStrictEqual(recs.map((p) => p.id), [c.id, a.id])
})

test('topNForUser falls back to popularity (ranked by sales) for a cold-start user', async () => {
  // B sold 3, A sold 1 → popularity order must be [B, A], not product-id order.
  const order = await Order.create({ UserId: user.id, total: 70, paymentMethod: 'mtn_momo', status: 'paid' })
  await OrderItem.create({ OrderId: order.id, ProductId: b.id, quantity: 3, unitPrice: 20 })
  await OrderItem.create({ OrderId: order.id, ProductId: a.id, quantity: 1, unitPrice: 10 })

  const recs = await topNForUser(99999 /* no recs */, 5, 'personalised')
  assert.deepStrictEqual(recs.map((p) => p.id), [b.id, a.id],
    'popularity ranking (sales DESC) must be preserved, not re-sorted by id')
})

test("topNForUser 'baseline' variant ignores personalised recs (popularity)", async () => {
  const recs = await topNForUser(user.id, 5, 'baseline')
  assert.deepStrictEqual(recs.map((p) => p.id), [b.id, a.id])
})

test('topNForProduct serves item-item similarities, falls back excluding self', async () => {
  await ItemSimilarity.bulkCreate([
    { productId: a.id, similarProductId: b.id, score: 0.8, rank: 1 },
    { productId: a.id, similarProductId: c.id, score: 0.5, rank: 2 },
  ])
  const recs = await topNForProduct(a.id, 5, 'personalised')
  assert.deepStrictEqual(recs.map((p) => p.id), [b.id, c.id])

  // Product C has no similarities → popularity fallback: must exclude C itself
  // (no self-recommendation) and surface the most-purchased product B.
  const fallback = await topNForProduct(c.id, 5, 'personalised')
  const ids = fallback.map((p) => p.id)
  assert.ok(ids.length > 0, 'fallback is non-empty')
  assert.ok(!ids.includes(c.id), 'fallback excludes the seed product itself')
  assert.ok(ids.includes(b.id), 'fallback includes the most-purchased product')
})

test('cleanup', async () => { await sequelize.close() })
