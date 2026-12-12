# Briefcase AI native pricing

Install `npm install @briefcase-ai/native` on Node.js 26 or newer. Save the following
as `pricing.mjs` and run `node pricing.mjs`. The binary must match your OS and CPU.
This example uses local list prices and synthetic token counts. It makes no provider request.

```js
import { CostCalculator, normalizeModelId } from "@briefcase-ai/native";

const calc = new CostCalculator();
const name = normalizeModelId("us.amazon.nova-pro-v1:0");
const cost = calc.estimateCost(name, 100_000, 1_000);
if (Math.abs(cost.totalCost - 0.0832) > 1e-9) throw new Error("Review the rate table");
console.log(name);
try {
  calc.estimateCost("not-a-model", 10, 10);
} catch (error) {
  if (!String(error).includes("not-a-model")) throw error;
  console.log("unknown model");
}
```

Expect `nova-pro` then `unknown model`. For an unknown ID, check `calc.modelIds()`.
A missing price is not a zero-cost call. Compare estimates with your own contracted rates.
