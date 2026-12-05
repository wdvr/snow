import SwiftUI

struct ResortDetailView: View {
    let resort: WatchResortSnapshot
    let units: WatchUnits

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Image(systemName: resort.snowQuality.icon)
                    Text(resort.snowQuality.displayName)
                    Spacer()
                    if let score = resort.snowScore {
                        Text("\(score)")
                            .font(.title3.monospacedDigit().bold())
                            .accessibilityLabel("Score \(score)")
                    }
                }
                .font(.headline)
                .foregroundStyle(resort.snowQuality.color)

                if !resort.location.isEmpty {
                    Text(resort.location)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }

                DetailRow(title: "Fresh snow", value: units.snow(resort.freshSnowCm), icon: "snowflake")
                DetailRow(title: "Next 48h", value: units.snow(resort.predictedSnow48hCm), icon: "cloud.snow")
                DetailRow(title: "Snow depth", value: units.snow(resort.snowDepthCm), icon: "ruler")
                DetailRow(title: "Temperature", value: units.temperature(resort.temperatureC), icon: "thermometer.medium")

                if let updatedAt = resort.updatedAt {
                    Text("Updated \(updatedAt, format: .relative(presentation: .named))")
                        .font(.caption2)
                        .foregroundStyle(WatchSnapshotStore.isStale(resort) ? .orange : .secondary)
                }
            }
            .padding(.horizontal, 4)
        }
        .navigationTitle(resort.name)
    }
}

private struct DetailRow: View {
    let title: String
    let value: String
    let icon: String

    var body: some View {
        HStack {
            Label(title, systemImage: icon)
                .font(.footnote)
            Spacer()
            Text(value)
                .font(.footnote.monospacedDigit().bold())
        }
        .accessibilityElement(children: .combine)
    }
}
