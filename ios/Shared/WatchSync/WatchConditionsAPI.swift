import Foundation

/// Fetches favorite-resort conditions straight from the API when the watch
/// has a connection (Wi-Fi, cellular or through the phone). One batch request
/// per refresh; names and locations come from the phone so the watch never
/// downloads the full resort catalog.
struct WatchConditionsAPI: Sendable {
    static let baseURL = URL(string: "https://api.powderchaserapp.com")!
    /// The batch endpoint rejects more than 200 ids.
    static let maxBatchSize = 200

    var session: URLSession = {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 10
        config.timeoutIntervalForResource = 20
        return URLSession(configuration: config)
    }()

    /// `apiBaseURL` is the backend the phone uses (see `WatchSyncPayload.apiBaseURL`).
    func fetchConditions(for resortIds: [String], apiBaseURL: String? = nil) async throws -> [String: WatchConditionsUpdate] {
        let ids = Array(resortIds.prefix(Self.maxBatchSize))
        guard !ids.isEmpty else { return [:] }

        var components = URLComponents(
            url: (apiBaseURL.flatMap(URL.init(string:)) ?? Self.baseURL).appendingPathComponent("api/v1/snow-quality/batch"),
            resolvingAgainstBaseURL: false
        )!
        components.queryItems = [URLQueryItem(name: "resort_ids", value: ids.joined(separator: ","))]

        let (data, response) = try await session.data(from: components.url!)
        if let http = response as? HTTPURLResponse, http.statusCode != 200 {
            throw URLError(.badServerResponse)
        }
        return try Self.decode(data)
    }

    /// Entries the backend could not score (`{"error": ...}`, or `unknown` with
    /// no data) are left out, so the cached values for those resorts stay on
    /// screen with their older timestamp.
    static func decode(_ data: Data) throws -> [String: WatchConditionsUpdate] {
        let response = try JSONDecoder().decode(BatchResponse.self, from: data)
        var updates: [String: WatchConditionsUpdate] = [:]
        for (resortId, entry) in response.results {
            guard let quality = entry.overallQuality,
                  WatchSnowQuality(fromString: quality) != .unknown else { continue }
            updates[resortId] = WatchConditionsUpdate(
                quality: quality,
                snowScore: entry.snowScore,
                temperatureC: entry.temperatureC,
                freshSnowCm: entry.snowfallFreshCm,
                snowDepthCm: entry.snowDepthCm,
                predictedSnow48hCm: entry.predictedSnow48hCm,
                updatedAt: WatchDateParsing.parse(entry.lastUpdated)
            )
        }
        return updates
    }

    private struct BatchResponse: Decodable {
        let results: [String: BatchEntry]
    }

    private struct BatchEntry: Decodable {
        let overallQuality: String?
        let snowScore: Int?
        let temperatureC: Double?
        let snowfallFreshCm: Double?
        let snowDepthCm: Double?
        let predictedSnow48hCm: Double?
        let lastUpdated: String?

        enum CodingKeys: String, CodingKey {
            case overallQuality = "overall_quality"
            case snowScore = "snow_score"
            case temperatureC = "temperature_c"
            case snowfallFreshCm = "snowfall_fresh_cm"
            case snowDepthCm = "snow_depth_cm"
            case predictedSnow48hCm = "predicted_snow_48h_cm"
            case lastUpdated = "last_updated"
        }
    }
}
