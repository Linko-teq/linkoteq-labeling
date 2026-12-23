import test from "node:test";
import assert from "node:assert/strict";
import { canExportToGpt7, GPT7_BOUNDARY } from "../lib/structural-labeling/contract.ts";
import { applyAffine, assertFiniteInvertible } from "../lib/structural-labeling/coordinates.ts";
import { buildGpt7IntakePackage } from "../lib/structural-labeling/gpt7.ts";

test("rotation and translation preserve point conventions", () => {
  assert.deepEqual(applyAffine([0,1,-1,0,10,20], {x:3,y:4}), {x:6,y:23});
});
test("singular and nonfinite transforms fail", () => {
  assert.throws(() => assertFiniteInvertible([1,2,2,4,0,0]), /invertible/);
  assert.throws(() => assertFiniteInvertible([1,0,0,1,NaN,0]), /finite/);
});
test("approval and validated transform are both required", () => {
  const valid = {transform_validation_state:"validated"};
  assert.equal(canExportToGpt7("draft", valid), false);
  assert.equal(canExportToGpt7("owner-approved", null), false);
  assert.equal(canExportToGpt7("owner-approved", valid), true);
});
test("package builder rejects unapproved evidence", () => {
  const candidate = {id:"1",source_id:"2",page_id:"3",project_group_id:"4",source_ref:"fixture",source_sha256:"a".repeat(64),original_filename:"fixture.pdf",workflow_state:"draft"};
  assert.throws(() => buildGpt7IntakePackage({candidate}), /owner_approval_required/);
});
test("export grants no training or engineering authority", () => {
  assert.deepEqual(Object.values(GPT7_BOUNDARY), [false,false,false,false]);
});
