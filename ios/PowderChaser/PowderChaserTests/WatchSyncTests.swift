import XCTest
@testable import PowderChaser

final class WatchSyncTests: XCTestCase {

    private func snapshot(
        _ id: String,
        quality: String,
        fresh: Double? = nil,
        depth: Double? = nil,
        updatedAt: Date? = nil
    ) -> WatchResortSnapshot {
        WatchResortSnapshot(
            resortId: id,
            name: id.capitalized,
            location: "",
            quality: quality,
            snowScore: nil,
            temperatureC: nil,
            freshSnowCm: fresh,
            snowDepthCm: depth,
            predictedSnow48hCm: nil,
            updatedAt: updatedAt
        )
    }

    private func summary(
        _ id: String,
        quality: String,
        depth: Double? = nil,
        fresh: Double? = nil,
        lastUpdated: String? = nil
    ) throws -> SnowQualitySummaryLight {
        var json: [String: Any] = ["resort_id": id, "overall_quality": quality]
        if let depth { json["snow_depth_cm"] = depth }
        if let fresh { json["snowfall_fresh_cm"] = fresh }
        if let lastUpdated { json["last_updated"] = lastUpdated }
        let data = try JSONSerialization.data(withJSONObject: json)
        return try JSONDecoder().decode(SnowQualitySummaryLight.self, from: data)
    }

    // MARK: - Payload

    func testPayloadRoundTripsThroughApplicationContext() throws {
        let payload = WatchSyncPayload(
            favoriteIds: ["big-white", "whistler"],
            resorts: [
                snapshot("big-white", quality: "good", fresh: 4, depth: 120, updatedAt: Date(timeIntervalSince1970: 1_700_000_000)),
                snapshot("whistler", quality: "powder_day", fresh: nil, depth: nil),
            ],
            units: WatchUnits(fahrenheit: true, inches: false),
            sentAt: Date(timeIntervalSince1970: 1_700_000_100)
        )

        let decoded = WatchSyncPayload(applicationContext: try payload.applicationContext())

        XCTAssertEqual(decoded, payload)
        XCTAssertNil(decoded?.resorts[1].snowDepthCm, "Missing depth must stay missing, not become 0")
    }

    func testPayloadFromNewerVersionIsIgnored() throws {
        var payload = WatchSyncPayload(favoriteIds: [], resorts: [], units: WatchUnits(), sentAt: Date())
        payload.version = WatchSyncPayload.currentVersion + 1
        XCTAssertNil(WatchSyncPayload(applicationContext: try payload.applicationContext()))
        XCTAssertNil(WatchSyncPayload(applicationContext: ["other": 1]))
    }

    func testRankedResortsBestQualityFirstThenFreshSnow() {
        let payload = WatchSyncPayload(
            favoriteIds: ["a", "b", "c", "d"],
            resorts: [
                snapshot("a", quality: "poor", fresh: 30),
                snapshot("b", quality: "great", fresh: 2),
                snapshot("c", quality: "great", fresh: 10),
                snapshot("d", quality: "unknown"),
                snapshot("not-a-favorite", quality: "champagne_powder"),
            ],
            units: WatchUnits(),
            sentAt: Date()
        )

        XCTAssertEqual(payload.rankedResorts.map(\.resortId), ["c", "b", "a", "d"])
    }

    func testHasSameContentIgnoresSentAt() {
        let first = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "good")], units: WatchUnits(), sentAt: Date(timeIntervalSince1970: 1))
        var second = first
        second.sentAt = Date(timeIntervalSince1970: 2)
        XCTAssertTrue(first.hasSameContent(as: second))

        second.units.inches = true
        XCTAssertFalse(first.hasSameContent(as: second))
    }

    // MARK: - Merging

    func testMergingFreshConditionsKeepsCachedValuesForMissingResorts() {
        let old = Date(timeIntervalSince1970: 1_000)
        let now = Date(timeIntervalSince1970: 2_000)
        let payload = WatchSyncPayload(
            favoriteIds: ["a", "b"],
            resorts: [
                snapshot("a", quality: "poor", fresh: 0, depth: 50, updatedAt: old),
                snapshot("b", quality: "good", fresh: 5, depth: 80, updatedAt: old),
            ],
            units: WatchUnits(),
            sentAt: old
        )
        let fresh = ["a": WatchConditionsUpdate(quality: "great", snowScore: 80, temperatureC: -5, freshSnowCm: 20, snowDepthCm: 70, predictedSnow48hCm: nil)]

        let merged = payload.merging(fresh: fresh, at: now)

        XCTAssertEqual(merged.resorts[0].quality, "great")
        XCTAssertEqual(merged.resorts[0].freshSnowCm, 20)
        XCTAssertEqual(merged.resorts[0].updatedAt, now)
        XCTAssertEqual(merged.resorts[0].name, "A")
        XCTAssertEqual(merged.resorts[1], payload.resorts[1], "Resorts the refresh did not return keep their cached values")
    }

    func testMergingUsesBackendTimestampWhenPresent() {
        let measured = Date(timeIntervalSince1970: 1_500)
        let payload = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "poor")], units: WatchUnits(), sentAt: Date())
        let fresh = ["a": WatchConditionsUpdate(quality: "good", updatedAt: measured)]

        XCTAssertEqual(payload.merging(fresh: fresh, at: Date(timeIntervalSince1970: 9_999)).resorts[0].updatedAt, measured)
    }

    func testMergingIgnoresOlderBatchReadings() {
        let newer = Date(timeIntervalSince1970: 2_000)
        let payload = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "great", fresh: 20, updatedAt: newer)], units: WatchUnits(), sentAt: newer)
        let stale = ["a": WatchConditionsUpdate(quality: "poor", freshSnowCm: 0, updatedAt: Date(timeIntervalSince1970: 1_000))]

        XCTAssertEqual(payload.merging(fresh: stale, at: Date(timeIntervalSince1970: 3_000)), payload)
    }

    func testReopeningReadingReplacesOutOfSeasonMarker() {
        let fetchedAt = Date(timeIntervalSince1970: 3_000)
        let closed = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "great", fresh: 0, updatedAt: nil)], units: WatchUnits(), sentAt: fetchedAt)
            .merging(fresh: ["a": WatchConditionsUpdate(quality: "out_of_season")], at: fetchedAt)
        XCTAssertEqual(closed.resorts[0].snowQuality, .outOfSeason)

        let reopened = closed.merging(fresh: ["a": WatchConditionsUpdate(quality: "good", freshSnowCm: 12, updatedAt: Date(timeIntervalSince1970: 2_000))], at: Date(timeIntervalSince1970: 4_000))
        XCTAssertEqual(reopened.resorts[0].snowQuality, .good)
        XCTAssertEqual(reopened.resorts[0].freshSnowCm, 12)
    }

    func testEnvironmentSwitchDropsReadingsFromPreviousBackend() {
        let production = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "great", fresh: 30, updatedAt: Date(timeIntervalSince1970: 2_000))], units: WatchUnits(), sentAt: Date(timeIntervalSince1970: 2_000))
        let staging = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "poor", fresh: 1, updatedAt: Date(timeIntervalSince1970: 1_000))], units: WatchUnits(), sentAt: Date(timeIntervalSince1970: 2_100), apiBaseURL: "https://staging.api.powderchaserapp.com")

        XCTAssertEqual(staging.keepingNewerConditions(from: production).resorts, staging.resorts)
    }

    func testApiBaseURLRoundTripsAndCountsAsContent() throws {
        let staging = WatchSyncPayload(favoriteIds: [], resorts: [], units: WatchUnits(), sentAt: Date(timeIntervalSince1970: 1), apiBaseURL: "https://staging.api.powderchaserapp.com")
        XCTAssertEqual(WatchSyncPayload(applicationContext: try staging.applicationContext())?.apiBaseURL, staging.apiBaseURL)

        var production = staging
        production.apiBaseURL = nil
        XCTAssertFalse(staging.hasSameContent(as: production))
    }

    func testPhonePayloadKeepsNewerWatchFetchedConditions() {
        let older = Date(timeIntervalSince1970: 1_000)
        let newer = Date(timeIntervalSince1970: 2_000)
        let onWatch = WatchSyncPayload(
            favoriteIds: ["a", "b"],
            resorts: [snapshot("a", quality: "great", fresh: 20, updatedAt: newer), snapshot("b", quality: "poor", updatedAt: older)],
            units: WatchUnits(),
            sentAt: older
        )
        var fromPhoneA = snapshot("a", quality: "poor", fresh: 0, updatedAt: older)
        fromPhoneA.name = "Renamed A"
        let fromPhone = WatchSyncPayload(
            favoriteIds: ["a", "b", "c"],
            resorts: [fromPhoneA, snapshot("b", quality: "good", updatedAt: newer), snapshot("c", quality: "decent")],
            units: WatchUnits(fahrenheit: true, inches: true),
            sentAt: newer
        )

        let result = fromPhone.keepingNewerConditions(from: onWatch)

        XCTAssertEqual(result.resorts[0].quality, "great", "Watch data is newer than the phone's")
        XCTAssertEqual(result.resorts[0].name, "Renamed A", "Names always come from the phone")
        XCTAssertEqual(result.resorts[1].quality, "good", "Phone data is newer than the watch's")
        XCTAssertEqual(result.resorts[2].quality, "decent")
        XCTAssertEqual(result.favoriteIds, ["a", "b", "c"])
        XCTAssertTrue(result.units.inches)
        XCTAssertEqual(fromPhone.keepingNewerConditions(from: nil), fromPhone)
    }

    // MARK: - Units and quality

    func testUnitsShowMissingValuesAsDashesNotZero() {
        let metric = WatchUnits()
        let imperial = WatchUnits(fahrenheit: true, inches: true)

        XCTAssertEqual(metric.snow(nil), "--")
        XCTAssertEqual(metric.snow(0), "0cm")
        XCTAssertEqual(metric.snow(12.6), "13cm")
        XCTAssertEqual(imperial.snow(25.4), "10\"")
        XCTAssertEqual(metric.temperature(nil), "--")
        XCTAssertEqual(metric.temperature(-3.4), "-3°")
        XCTAssertEqual(imperial.temperature(0), "32°")
    }

    func testQualityMappingIncludesLegacyValues() {
        XCTAssertEqual(WatchSnowQuality(fromString: "champagne_powder"), .champagnePowder)
        XCTAssertEqual(WatchSnowQuality(fromString: "fair"), .decent)
        XCTAssertEqual(WatchSnowQuality(fromString: "slushy"), .mediocre)
        XCTAssertEqual(WatchSnowQuality(fromString: "something_new"), .unknown)
        XCTAssertEqual(WatchSnowQuality(fromString: "out_of_season"), .outOfSeason)
        XCTAssertLessThan(WatchSnowQuality.outOfSeason.rank, WatchSnowQuality.unknown.rank)
        XCTAssertLessThan(WatchSnowQuality.powderDay.rank, WatchSnowQuality.horrible.rank)
    }

    func testStaleAfterSixHours() {
        let now = Date(timeIntervalSince1970: 100_000)
        XCTAssertFalse(WatchSnapshotStore.isStale(snapshot("a", quality: "good", updatedAt: now.addingTimeInterval(-3600)), now: now))
        XCTAssertTrue(WatchSnapshotStore.isStale(snapshot("a", quality: "good", updatedAt: now.addingTimeInterval(-7 * 3600)), now: now))
        XCTAssertTrue(WatchSnapshotStore.isStale(snapshot("a", quality: "good"), now: now))
    }

    func testSnapshotStoreRoundTrip() throws {
        let suite = "WatchSyncTests-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = WatchSnapshotStore(defaults: defaults)
        XCTAssertNil(store.load())

        let payload = WatchSyncPayload(favoriteIds: ["a"], resorts: [snapshot("a", quality: "good", depth: 0)], units: WatchUnits(), sentAt: Date(timeIntervalSince1970: 5))
        store.save(payload)
        XCTAssertEqual(store.load(), payload)
    }

    func testDateParsingHandlesBackendFormats() {
        XCTAssertEqual(WatchDateParsing.parse("2026-01-02T03:04:05+00:00"), Date(timeIntervalSince1970: 1_767_323_045))
        XCTAssertEqual(WatchDateParsing.parse("2026-01-02T03:04:05Z"), Date(timeIntervalSince1970: 1_767_323_045))
        XCTAssertEqual(WatchDateParsing.parse("2026-01-02T03:04:05"), Date(timeIntervalSince1970: 1_767_323_045))
        XCTAssertEqual(WatchDateParsing.parse("2026-01-02T03:04:05.500000+00:00")?.timeIntervalSince1970 ?? 0, 1_767_323_045.5, accuracy: 0.001)
        XCTAssertEqual(WatchDateParsing.parse("2026-01-02T03:04:05.123456")?.timeIntervalSince1970 ?? 0, 1_767_323_045.123, accuracy: 0.01)
        XCTAssertNil(WatchDateParsing.parse(nil))
        XCTAssertNil(WatchDateParsing.parse("not a date"))
    }

    // MARK: - Batch API decoding

    func testBatchDecodingSkipsErrorsAndUnknownEntries() throws {
        let json = """
        {
          "results": {
            "big-white": {"overall_quality": "great", "snow_score": 78, "temperature_c": -7.5,
                          "snowfall_fresh_cm": 15.0, "snow_depth_cm": 180.0, "predicted_snow_48h_cm": 8.0,
                          "last_updated": "2026-01-02T03:04:05"},
            "no-depth": {"overall_quality": "decent", "snow_depth_cm": null},
            "broken": {"error": "boom"},
            "closed": {"overall_quality": "out_of_season"},
            "no-data": {"overall_quality": "unknown"}
          },
          "last_updated": "2026-01-02T03:04:05+00:00",
          "resort_count": 4
        }
        """
        let updates = try WatchConditionsAPI.decode(Data(json.utf8))

        XCTAssertEqual(Set(updates.keys), ["big-white", "no-depth", "closed"])
        XCTAssertEqual(updates["closed"]?.quality, "out_of_season", "Out-of-season replaces last season's conditions")
        XCTAssertEqual(updates["big-white"], WatchConditionsUpdate(
            quality: "great", snowScore: 78, temperatureC: -7.5, freshSnowCm: 15,
            snowDepthCm: 180, predictedSnow48hCm: 8, updatedAt: Date(timeIntervalSince1970: 1_767_323_045)
        ))
        XCTAssertNil(updates["no-depth"]?.snowDepthCm, "A null depth stays unknown")
    }

    func testBatchSizeIsCappedAtBackendLimit() {
        XCTAssertEqual(WatchConditionsAPI.maxBatchSize, 200)
    }

    // MARK: - Phone payload (two-source zero-depth rule)

    func testPhonePayloadShowsBackendVerdictWhenOneSourceReportsZeroDepth() throws {
        // One source reported 0 depth while another reported snow, so the
        // backend kept a skiable verdict. The watch must show that verdict and
        // must not turn the single zero into "Not Skiable".
        let resort = try XCTUnwrap(Resort.sampleResorts.first { $0.id == "big-white" })
        let summaries = ["big-white": try summary("big-white", quality: "good", depth: 0, fresh: 3, lastUpdated: "2026-01-02T03:04:05")]

        let payload = WatchSyncService.makePayload(
            favoriteIds: ["big-white"],
            resorts: [resort],
            summaries: summaries,
            units: UnitPreferences(),
            now: Date(timeIntervalSince1970: 0)
        )

        let snapshot = try XCTUnwrap(payload.resorts.first)
        XCTAssertEqual(snapshot.snowQuality, .good)
        XCTAssertNotEqual(snapshot.snowQuality, .horrible)
        XCTAssertEqual(snapshot.snowDepthCm, 0)
        XCTAssertEqual(snapshot.name, resort.name)
        XCTAssertEqual(snapshot.location, resort.displayLocation)
        XCTAssertEqual(snapshot.updatedAt, Date(timeIntervalSince1970: 1_767_323_045))
    }

    func testPhonePayloadKeepsMissingSummaryValuesMissing() throws {
        let resort = try XCTUnwrap(Resort.sampleResorts.first { $0.id == "big-white" })
        var units = UnitPreferences()
        units.temperature = .fahrenheit
        units.snowDepth = .inches

        let payload = WatchSyncService.makePayload(
            favoriteIds: ["big-white", "unknown-resort"],
            resorts: [resort],
            summaries: [:],
            units: units
        )

        XCTAssertEqual(payload.favoriteIds, ["big-white", "unknown-resort"])
        XCTAssertEqual(payload.resorts.map(\.resortId), ["big-white"], "Resorts with no name or data are left out")
        XCTAssertEqual(payload.resorts[0].snowQuality, .unknown)
        XCTAssertNil(payload.resorts[0].snowDepthCm)
        XCTAssertNil(payload.resorts[0].freshSnowCm)
        XCTAssertEqual(payload.units, WatchUnits(fahrenheit: true, inches: true))
    }
}
