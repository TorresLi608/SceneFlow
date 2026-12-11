import assert from "node:assert/strict";
import test from "node:test";

// @ts-expect-error Node's type stripping executes this TypeScript source directly.
import { acceptsUploadedVideoReferences, isSupportedVideoConfig } from "./model-providers.ts";

test("isSupportedVideoConfig accepts all catalog video providers including gemini", () => {
  for (const [provider, modelSeries] of [
    ["gemini", "omni1.2-flash"],
    ["gemini", "veo-3.1-generate-preview"],
    ["google", "gemini-omni-1.2-flash"],
    ["doubao", "doubao-seedance-2.0"],
    ["qwen", "happywan-prime"],
    ["grok", "grok-imagine-video"],
    ["sand", "magi-2"],
  ] as const) {
    assert.equal(
      isSupportedVideoConfig({
        purpose: "video",
        provider,
        isEnabled: true,
        modelSeries,
      }),
      true,
      `expected ${provider}/${modelSeries} to be selectable`,
    );
  }

  assert.equal(
    isSupportedVideoConfig({
      purpose: "video",
      provider: "gemini",
      isEnabled: false,
      modelSeries: "omni1.2-flash",
    }),
    false,
  );
  assert.equal(
    isSupportedVideoConfig({
      purpose: "image",
      provider: "gemini",
      isEnabled: true,
      modelSeries: "Nano Banana 3",
    }),
    false,
  );
});

test("acceptsUploadedVideoReferences enables local uploads for gemini, qwen, grok, and sand", () => {
  assert.equal(acceptsUploadedVideoReferences("gemini"), true);
  assert.equal(acceptsUploadedVideoReferences("google"), true);
  assert.equal(acceptsUploadedVideoReferences("qwen"), true);
  assert.equal(acceptsUploadedVideoReferences("grok"), true);
  assert.equal(acceptsUploadedVideoReferences("sand"), true);
  assert.equal(acceptsUploadedVideoReferences("doubao"), false);
  assert.equal(acceptsUploadedVideoReferences(undefined), false);
});
