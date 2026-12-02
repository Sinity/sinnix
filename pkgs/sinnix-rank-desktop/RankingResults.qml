import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: results
    objectName: "rankingResults"
    title: "Ranking results"
    modal: true
    standardButtons: Dialog.Close
    required property var rankController

    readonly property bool showHistory: tabs.currentIndex === 1
    readonly property var snapshot: visible ? rankController.results : ({})
    readonly property var rows: (showHistory ? snapshot.history : snapshot.leaderboard) || []
    readonly property var filteredRows: {
        const query = search.text.trim().toLowerCase()
        if (!query) return rows
        return rows.filter(row => {
            const words = showHistory ? [...row.titles, row.name_a, row.name_b, row.a, row.b,
                                           row.file_a, row.file_b, ...(row.set || [])] : [row.title, row.id]
            return words.some(value => String(value ?? "").toLowerCase().includes(query))
        })
    }

    onOpened: rankController.open_results()

    function outcome(row) {
        if (row.set?.length) {
            const index = row.set.indexOf(row.winner)
            return index >= 0 ? "Preferred " + row.titles[index] : "Skipped"
        }
        if (row.outcome === 0.5) return "Tie"
        if (row.outcome === 1 || row.outcome === 0) return "Preferred " + row.titles[row.outcome === 1 ? 0 : 1]
        return "Incomparable"
    }

    function details(row) {
        const files = [[row.file_a, row.name_a], [row.file_b, row.name_b]]
            .filter(file => file[0]).map(file => "#" + file[0] + (file[1] ? " " + file[1] : "")).join("  /  ")
        const date = (row.at || "").slice(0, 16).replace("T", " ")
        const left = Math.round(row.p * 100)
        const prediction = typeof row.p === "number"
            ? "Before vote · Left " + left + "% · Right " + (100 - left) + "%" + (row.low_evidence ? " · limited evidence" : "")
            : "Prediction unavailable"
        return [date, outcome(row), files || "Scene IDs " + (row.set || [row.a, row.b]).join(", "), prediction]
            .filter(value => !!value).join("\n")
    }

    contentItem: ColumnLayout {
        spacing: 8
        TabBar {
            id: tabs
            Layout.fillWidth: true
            TabButton { text: "Leaderboard" }
            TabButton { text: "History" }
        }
        RowLayout {
            Layout.fillWidth: true
            TextField {
                id: search
                Layout.fillWidth: true
                placeholderText: results.showHistory ? "Find a scene or file in history" : "Find a ranked scene"
                Accessible.name: placeholderText
            }
            ToolButton {
                text: "Refresh"
                enabled: !results.rankController.busy
                onClicked: results.rankController.open_results()
            }
        }
        Label {
            Layout.fillWidth: true
            visible: results.rankController.busy || results.rankController.failed || !results.filteredRows.length
            text: results.rankController.busy ? "Loading rankings…" :
                  results.rankController.failed ? results.rankController.message : "No matching results"
            wrapMode: Text.Wrap
        }
        ListView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            spacing: 2
            model: results.filteredRows
            ScrollBar.vertical: ScrollBar {}
            delegate: Rectangle {
                required property var modelData
                width: ListView.view.width - 12
                height: labels.implicitHeight + 14
                radius: 4
                color: "#1b2027"
                ColumnLayout {
                    id: labels
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 7
                    Label {
                        Layout.fillWidth: true
                        text: results.showHistory ? modelData.titles.join("  /  ") :
                              modelData.userMatches > 0 ? "#" + modelData.rank + "  " + modelData.title : modelData.title
                        textFormat: Text.PlainText
                        font.weight: Font.DemiBold
                        elide: Text.ElideRight
                    }
                    Label {
                        Layout.fillWidth: true
                        text: results.showHistory ? results.details(modelData) :
                              modelData.userMatches ? modelData.userMatches + " comparisons" : "No recorded preferences"
                        textFormat: Text.PlainText
                        color: "#aebac7"
                        wrapMode: Text.Wrap
                    }
                }
            }
        }
    }
}
