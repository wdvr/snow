import SwiftUI
import WidgetKit

struct ComplicationEntry: TimelineEntry {
    let date: Date
    let resort: WatchResortSnapshot?
    let units: WatchUnits

    static let placeholder = ComplicationEntry(
        date: Date(),
        resort: WatchResortSnapshot(
            resortId: "placeholder",
            name: "Whistler",
            location: "BC, Canada",
            quality: WatchSnowQuality.great.rawValue,
            snowScore: 82,
            temperatureC: -6,
            freshSnowCm: 18,
            snowDepthCm: 240,
            predictedSnow48hCm: 12,
            updatedAt: Date()
        ),
        units: WatchUnits()
    )
}

/// Shows the best-ranked favorite. Refreshes from the API when it can and
/// falls back to the conditions the watch app saved last.
struct ComplicationProvider: TimelineProvider {
    private let store = WatchSnapshotStore()
    private let api = WatchConditionsAPI()

    func placeholder(in context: Context) -> ComplicationEntry { .placeholder }

    func getSnapshot(in context: Context, completion: @escaping (ComplicationEntry) -> Void) {
        completion(context.isPreview ? .placeholder : entry(for: store.load()))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<ComplicationEntry>) -> Void) {
        Task {
            var payload = store.load()
            if let current = payload, !current.favoriteIds.isEmpty,
               let fresh = try? await api.fetchConditions(for: current.favoriteIds, apiBaseURL: current.apiBaseURL) {
                // Re-read: the watch app may have saved new favorites during the fetch.
                let merged = (store.load() ?? current).merging(fresh: fresh, at: Date())
                store.save(merged)
                payload = merged
            }
            let next = Calendar.current.date(byAdding: .minute, value: 30, to: Date()) ?? Date().addingTimeInterval(1800)
            completion(Timeline(entries: [entry(for: payload)], policy: .after(next)))
        }
    }

    private func entry(for payload: WatchSyncPayload?) -> ComplicationEntry {
        ComplicationEntry(date: Date(), resort: payload?.rankedResorts.first, units: payload?.units ?? WatchUnits())
    }
}

struct BestFavoriteComplication: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "BestFavoriteComplication", provider: ComplicationProvider()) { entry in
            ComplicationView(entry: entry)
                .containerBackground(.fill.tertiary, for: .widget)
        }
        .configurationDisplayName("Best Favorite")
        .description("Snow quality at your best favorite resort.")
        .supportedFamilies([.accessoryCircular, .accessoryRectangular, .accessoryInline, .accessoryCorner])
    }
}

struct ComplicationView: View {
    @Environment(\.widgetFamily) private var family
    let entry: ComplicationEntry

    var body: some View {
        if let resort = entry.resort {
            switch family {
            case .accessoryCircular:
                ZStack {
                    AccessoryWidgetBackground()
                    VStack(spacing: 0) {
                        Image(systemName: resort.snowQuality.icon)
                            .font(.title3)
                        Text(entry.units.snow(resort.freshSnowCm))
                            .font(.caption2.monospacedDigit())
                            .minimumScaleFactor(0.6)
                    }
                }
            case .accessoryRectangular:
                VStack(alignment: .leading, spacing: 1) {
                    Text(resort.name)
                        .font(.headline)
                        .lineLimit(1)
                    Label(resort.snowQuality.displayName, systemImage: resort.snowQuality.icon)
                        .font(.caption)
                    Text("\(entry.units.snow(resort.freshSnowCm)) fresh · \(entry.units.temperature(resort.temperatureC))")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            case .accessoryCorner:
                Image(systemName: resort.snowQuality.icon)
                    .font(.title3)
                    .widgetLabel {
                        Text("\(resort.name) \(entry.units.snow(resort.freshSnowCm))")
                    }
            default:
                Text("\(resort.name): \(resort.snowQuality.displayName)")
            }
        } else {
            switch family {
            case .accessoryInline:
                Text("Powder Chaser")
            case .accessoryRectangular:
                VStack(alignment: .leading) {
                    Text("Powder Chaser").font(.headline)
                    Text("Add favorites on iPhone").font(.caption2)
                }
            default:
                Image(systemName: "snowflake")
            }
        }
    }
}
