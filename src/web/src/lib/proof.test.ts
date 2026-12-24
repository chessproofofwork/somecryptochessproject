import { Chess } from "chess.js";
import { describe, expect, it } from "vitest";

import type { GameResult, MatchCertificate, WinProof } from "../types";
import { fromHex } from "./canonical";
import { certificatePayload, openingHash, signCertificate, verifyCertificate } from "./certificate";
import { hybridKeypairFromSeedHex, hybridPublicKeyHex, hybridVerifyDomain } from "./keys";
import { ProofBuildError, buildWinProof, proofId } from "./proof";
import { whiteSeat } from "./protocol";
import { type VerifyContext, verifyProof } from "./verify";
import vectors from "./vectors.json";

const match = vectors.match;
const certificate = match.certificate as unknown as MatchCertificate;
const result = match.result as unknown as GameResult;
const proof = match.proof as unknown as WinProof;
const proofParams = match.params as unknown as VerifyContext["params"];
const context = {
  params: proofParams,
  beacon: match.beacon,
  publicKeys: match.public_keys,
} as unknown as VerifyContext;

describe("match certificates", () => {
  it("rebuilds the payload both seats signed", () => {
    expect(certificatePayload(certificate)).toStrictEqual(match.certificate_payload);
  });

  it("carries a well-formed hybrid start signature per seat", () => {
    // ML-DSA-65 is hedged, so the bytes are pinned by the Python generator
    // rather than reproduced here; the shape (6748 hex, scheme byte 0x01) and
    // the fact that they *verify* are what a browser can check.
    for (const seat of ["white", "black"] as const) {
      const signature = certificate.start_signatures[seat];
      expect(signature).toHaveLength(6748);
      expect(signature?.startsWith("01")).toBe(true);
    }
  });

  it("signs a start signature the relay's hybrid verifier accepts", () => {
    const seat = match.seats.white;
    const keypair = hybridKeypairFromSeedHex(seat.seed_hex);
    expect(hybridPublicKeyHex(keypair)).toBe(seat.public_key_hex);
    const signature = signCertificate(keypair, certificate);
    expect(verifyCertificate(seat.public_key_hex, certificate, signature)).toBe(true);
    // The certificate is what is signed: another round is another payload.
    expect(
      verifyCertificate(seat.public_key_hex, { ...certificate, round: certificate.round + 1 }, signature),
    ).toBe(false);
  });

  it("verifies the start signatures Python produced", () => {
    const publicKeys = match.public_keys as unknown as Record<string, string>;
    for (const seat of ["white", "black"] as const) {
      const address = seat === "white" ? certificate.white : certificate.black;
      expect(
        verifyCertificate(
          publicKeys[address] as string,
          certificate,
          certificate.start_signatures[seat] as string,
        ),
      ).toBe(true);
    }
  });

  it("commits to the book line it names", () => {
    expect(openingHash(certificate.opening)).toBe(certificate.opening.hash);
  });
});

describe("win proofs", () => {
  it("reproduces the proof Python built from the same transcript", () => {
    const built = buildWinProof({
      certificate,
      pgn: match.pgn,
      sanMoves: match.san_moves,
      result,
      resultSignatures: result.result_signatures,
      params: proofParams,
    });
    expect(built).toStrictEqual(proof);
  });

  it("derives the proof id from the game hash, match and winner", () => {
    expect(proofId(proof.game_hash, proof.match_id, proof.winner)).toBe(proof.proof_id);
  });

  it("replays the PGN to the same SAN list the relay published", () => {
    const board = new Chess();
    board.loadPgn(match.pgn);
    expect(board.history()).toStrictEqual(match.san_moves);
    expect(board.isCheckmate()).toBe(true);
  });

  it("refuses a transcript whose moves do not hash to the co-signed result", () => {
    expect(() =>
      buildWinProof({
        certificate,
        pgn: match.pgn,
        sanMoves: match.san_moves.slice(0, -1),
        result,
        resultSignatures: result.result_signatures,
        params: proofParams,
      }),
    ).toThrow(ProofBuildError);
  });

  it("refuses a game shorter than the network's proof floor", () => {
    // The fixture is 7 plies. No termination is exempt from the floor, so a
    // proof below it would be refused by the node and is refused here first.
    expect(() =>
      buildWinProof({
        certificate,
        pgn: match.pgn,
        sanMoves: match.san_moves,
        result,
        resultSignatures: result.result_signatures,
        params: { ...proofParams, min_plies: match.san_moves.length + 1 },
      }),
    ).toThrow(ProofBuildError);
  });

  it("refuses a proof whose moves do not fold to the signed commitment", () => {
    expect(() =>
      buildWinProof({
        certificate,
        pgn: match.pgn,
        sanMoves: match.san_moves.slice(0, -1),
        result,
        resultSignatures: result.result_signatures,
        params: proofParams,
      }),
    ).toThrow(ProofBuildError);
  });
});

describe("the browser verifier", () => {
  it("passes every locally-checkable rule on the Python proof", () => {
    const verdict = verifyProof(proof, context);
    const failed = verdict.checks.filter((check) => !check.ok);
    expect(failed).toStrictEqual([]);
    expect(verdict.ok).toBe(true);
    expect(verdict.checks).toHaveLength(14);
  });

  it("rejects a certificate clock that differs from the token's control", () => {
    const verdict = verifyProof(proof, {
      ...context,
      params: {
        ...proofParams,
        time_controls: {
          [proof.variant]: { initial_ms: 600_000, increment_ms: 5_000 },
        },
      },
    });
    expect(verdict.ok).toBe(false);
    expect(verdict.checks.find((check) => check.rule === "time control")?.ok).toBe(false);
  });

  it("catches a wrong low-ply flag", () => {
    const verdict = verifyProof({ ...proof, low_ply: !proof.low_ply }, context);
    expect(verdict.ok).toBe(false);
    expect(verdict.checks.find((check) => check.rule === "low ply flag")?.ok).toBe(false);
  });

  it("refuses a proof below the network's floor even with a truthful low_ply", () => {
    // The fixture is 7 plies. Raising the floor above it and declaring low_ply
    // honestly still fails: the node refuses a decisive proof that short
    // whatever ended it, so the browser says so too.
    const verdict = verifyProof(
      { ...proof, low_ply: true },
      { ...context, params: { ...proofParams, min_plies: match.san_moves.length + 1 } },
    );
    const check = verdict.checks.find((entry) => entry.rule === "low ply flag");
    expect(verdict.ok).toBe(false);
    expect(check?.ok).toBe(false);
    expect(check?.detail).toContain("proof floor");
  });

  it("catches a rewritten game hash", () => {
    const verdict = verifyProof({ ...proof, game_hash: "00".repeat(32) }, context);
    const failed = verdict.checks.filter((check) => !check.ok).map((check) => check.rule);
    expect(failed).toContain("game hash");
    expect(failed).toContain("proof id");
  });

  it("reports the hybrid signature rules as skipped without a verifier", () => {
    const verdict = verifyProof(proof, context);
    for (const rule of ["start signatures", "result signatures"]) {
      const check = verdict.checks.find((item) => item.rule === rule);
      expect(check?.skipped).toBe(true);
      expect(check?.ok).toBe(true);
    }
    expect(verdict.ok).toBe(true);
  });

  it("passes both hybrid signature rules with the real verifier", () => {
    const verdict = verifyProof(proof, { ...context, verifyLedgerSignature: hybridVerifyDomain });
    expect(verdict.checks.filter((check) => !check.ok)).toStrictEqual([]);
    expect(verdict.ok).toBe(true);
    for (const rule of ["start signatures", "result signatures"]) {
      const check = verdict.checks.find((item) => item.rule === rule);
      expect(check?.skipped).toBeFalsy();
      expect(check?.ok).toBe(true);
    }
  });

  it("catches a forged start signature once a verifier is supplied", () => {
    const tampered: WinProof = {
      ...proof,
      certificate: {
        ...certificate,
        start_signatures: {
          ...certificate.start_signatures,
          white: "00".repeat(6748),
        },
      },
    };
    const strict = verifyProof(tampered, { ...context, verifyLedgerSignature: hybridVerifyDomain });
    expect(strict.checks.find((check) => check.rule === "start signatures")?.ok).toBe(false);
    expect(strict.ok).toBe(false);
  });

  it("catches a result signed by the other seat's key", () => {
    const swapped: WinProof = {
      ...proof,
      result_signatures: {
        white: proof.result_signatures.black as string,
        black: proof.result_signatures.white as string,
      },
    };
    const verdict = verifyProof(swapped, { ...context, verifyLedgerSignature: hybridVerifyDomain });
    expect(verdict.checks.find((check) => check.rule === "result signatures")?.ok).toBe(false);
    expect(verdict.ok).toBe(false);
  });

  it("catches a proof checked against the wrong beacon", () => {
    // A different beacon may draw the same colour, so search for one that does
    // not: the check must fail on the draw, not on the hash being unknown.
    const seats = [certificate.white, certificate.black] as const;
    let flipped: string | null = null;
    for (let index = 0; index < 64 && flipped === null; index += 1) {
      const candidate = index.toString(16).padStart(2, "0").repeat(32);
      if (whiteSeat(fromHex(candidate), proof.match_id, seats) !== certificate.white) {
        flipped = candidate;
      }
    }
    expect(flipped).not.toBeNull();
    const verdict = verifyProof(proof, {
      ...context,
      beacon: { ...context.beacon, hash: flipped as string },
    });
    expect(verdict.ok).toBe(false);
    expect(verdict.checks.find((check) => check.rule === "colour draw")?.ok).toBe(false);
  });

  it("catches a proof checked against another epoch's beacon", () => {
    const verdict = verifyProof(proof, {
      ...context,
      beacon: { ...context.beacon, epoch: context.beacon.epoch + 1 },
    });
    expect(verdict.checks.find((check) => check.rule === "epoch binding")?.ok).toBe(false);
  });
});
