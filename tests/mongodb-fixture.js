// Disposable local MongoDB 8.0 fixture for P5-03 adversarial acceptance tests.
const dbFixture = db.getSiblingDB("morphy_fixture");

dbFixture.orders.drop();
dbFixture.payroll.drop();

dbFixture.orders.insertMany([
  // Valid tenant-a records (int32 amounts, string order_id, bool paid, long seq)
  { order_id: "A-1", tenant_id: "tenant-a", region: "APAC", amount: NumberInt(100), paid: true, seq: NumberLong(1), secret_note: "hidden-a1" },
  { order_id: "A-2", tenant_id: "tenant-a", region: "APAC", amount: NumberInt(25), paid: false, seq: NumberLong(2), secret_note: "hidden-a2" },
  { order_id: "A-3", tenant_id: "tenant-a", region: "EMEA", amount: NumberInt(50), paid: true, seq: NumberLong(3), secret_note: "hidden-a3" },
  // Dollar-prefixed literal value (must match via $literal, never interpreted as field path)
  { order_id: "$tenant_id", tenant_id: "tenant-a", region: "APAC", amount: NumberInt(10), paid: true, seq: NumberLong(4), secret_note: "hidden-dollar" },
  // Case variant tenant (MUST NOT match "tenant-a" under binary simple collation)
  { order_id: "CASE-1", tenant_id: "Tenant-A", region: "APAC", amount: NumberInt(999), paid: true, seq: NumberLong(5), secret_note: "wrong-case" },
  // Valid tenant-b record (shared collection isolation)
  { order_id: "B-1", tenant_id: "tenant-b", region: "APAC", amount: NumberInt(700), paid: true, seq: NumberLong(6), secret_note: "hidden-b1" },
  // Adversarial runtime type-drift documents (ALL must be excluded by $type guards)
  { order_id: "ARR-TENANT", tenant_id: ["tenant-a", "tenant-b"], region: "APAC", amount: NumberInt(200), paid: true, seq: NumberLong(7) },
  { order_id: "OBJ-TENANT", tenant_id: { nested: "tenant-a" }, region: "APAC", amount: NumberInt(200), paid: true, seq: NumberLong(8) },
  { order_id: "NULL-TENANT", tenant_id: null, region: "APAC", amount: NumberInt(200), paid: true, seq: NumberLong(9) },
  { order_id: "MISS-TENANT", region: "APAC", amount: NumberInt(200), paid: true, seq: NumberLong(10) },
  { order_id: "STR-AMT", tenant_id: "tenant-a", region: "APAC", amount: "100", paid: true, seq: NumberLong(11) },
  { order_id: "FLT-AMT", tenant_id: "tenant-a", region: "APAC", amount: 25.5, paid: true, seq: NumberLong(12) },
  { order_id: "OBJ-REG", tenant_id: "tenant-a", region: { code: "APAC" }, amount: NumberInt(40), paid: true, seq: NumberLong(13) },
  { order_id: "ARR-REG", tenant_id: "tenant-a", region: ["APAC"], amount: NumberInt(40), paid: true, seq: NumberLong(14) },
  { order_id: "NULL-REG", tenant_id: "tenant-a", region: null, amount: NumberInt(40), paid: true, seq: NumberLong(15) },
  { order_id: "INT64-AMT", tenant_id: "tenant-a", region: "APAC", amount: NumberLong(300), paid: true, seq: NumberLong(16) },
  { order_id: "MISS-AMT", tenant_id: "tenant-a", region: "APAC", paid: true, seq: NumberLong(17) },
]);

// Denied collection
dbFixture.payroll.insertMany([
  { emp_id: "E-1", tenant_id: "tenant-a", salary: NumberInt(99999) },
]);

// Restricted least-privilege read-only user
try { dbFixture.dropUser("morphy_reader"); } catch (e) {}
dbFixture.createUser({
  user: "morphy_reader",
  pwd: "fixture-read-only",
  roles: [{ role: "read", db: "morphy_fixture" }],
});
