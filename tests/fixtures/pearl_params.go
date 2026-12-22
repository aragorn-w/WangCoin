// Copyright (c) 2025-2026 The Pearl Research Labs
// Use of this source code is governed by an ISC
// license that can be found in the LICENSE file.

package chaincfg

// An excerpt for a test: the names and fork heights of three networks.

type Params struct {
	Name string

	// Fp8ForkHeight is the block height at which the FP8 hardfork
	// activates: at and after it blocks must carry a V4 certificate
	// (wire.CertificateVersionV4). A value of 0 disables the fork.
	//
	// Must not activate before SaltedSeedForkHeight when that fork is
	// scheduled (V4 supersedes V3), or before MoEForkHeight otherwise.
	Fp8ForkHeight int32
}

var MainNetParams = Params{
	Name:        "mainnet",
	DNSSeeds: []DNSSeed{
		{"reef.seeder.pearlnetwork.net", false},
		{"tide.seeder.pearlnetwork.net", false},
		{"stream.seeder.pearlnetwork.net", false},
	},
	MoEForkHeight: 71935,
	DenseOnlyForkHeight: 91630,
	RankPenaltyForkHeight: 96251,
	SaltedSeedForkHeight: 99000,
	// The FP8 (V4) hardfork is not scheduled on mainnet: Fp8ForkHeight is unset.
	// TODO: When Fp8ForkHeight is set here, increase wire.ProtocolVersion in the same release. Once that height has
	// passed, raise peer.MinAcceptableProtocolVersion to that version.
}

var RegressionNetParams = Params{
	Name:        "regtest",
	DNSSeeds:    []DNSSeed{},
	MoEForkHeight: 1,
	RankPenaltyForkHeight: 1,
	SaltedSeedForkHeight: 1,
	// FP8 (V4) fork active from genesis; keep PowLimitBits easy enough for zkpow.MineV4 CPU generate.
	Fp8ForkHeight: 1,
}

var TestNetParams = Params{
	Name:        "testnet",
	DNSSeeds: []DNSSeed{
		{"reef.seeder.testnet.pearlnetwork.net", false},
		{"tide.seeder.testnet.pearlnetwork.net", false},
		{"stream.seeder.testnet.pearlnetwork.net", false},
	},
	MoEForkHeight: 1,
	DenseOnlyForkHeight: 28262,
	RankPenaltyForkHeight: 36763,
	SaltedSeedForkHeight: 38648,
	Fp8ForkHeight: 67415,
}
