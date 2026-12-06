import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: results
    objectName: "rankingResults"
    title: "Results" + (rankController.collection ? " · " + rankController.collection_label : "")
    modal: true
    standardButtons: Dialog.Close
    required property var rankController

    readonly property bool auditScope: rankController.scope === "all" || rankController.scope === "unknown"
    readonly property bool showHistory: auditScope || tabs.currentIndex === 2
    readonly property bool showUnjudged: !auditScope && tabs.currentIndex === 1
    readonly property var snapshot: visible ? rankController.results : ({})
    readonly property var guidance: snapshot.guidance || ({})
    readonly property var rows: (showHistory ? snapshot.history :
                                showUnjudged ? snapshot.unjudged : snapshot.leaderboard) || []
    readonly property var filteredRows: {
        const query = search.text.trim().toLowerCase()
        if (!query) return rows
        return rows.filter(row => {
            const words = showHistory ? [...row.titles, row.name_a, row.name_b, row.a, row.b,
                                           row.file_a, row.file_b, ...(row.set || [])] : [row.title, row.id]
            return words.some(value => String(value ?? "").toLowerCase().includes(query))
        })
    }

    property var playbackRows: []
    property int playbackIndex: -1
    property bool ordered: false
    property var playbackItem: ({})
    readonly property bool watching: playbackIndex >= 0

    function exactFiles(row) {
        if (row.files)
            return row.files.map(file => [file.id, file.basename || row.title])
        return [[row.file_a, row.name_a], [row.file_b, row.name_b]].filter(file => !!file[0])
    }

    function playRanked() {
        const files = filteredRows.filter(row => !!row.file_id).map(row => [row.file_id, row.title])
        if (files.length) startPlayback(files, true)
    }

    function startPlayback(files, queue) {
        ordered = queue
        playbackRows = files
        playAt(0)
    }

    function playAt(index) {
        if (index < 0 || index >= playbackRows.length) return
        if (player.item) player.item.stop()
        playbackIndex = index
        playbackItem = rankController.result_item(String(playbackRows[index][0]))
    }

    function stopPlayback() {
        if (player.item) player.item.stop()
        playbackIndex = -1
        playbackRows = []
        playbackItem = ({})
    }

    function stamp(milliseconds) {
        const seconds = Math.floor(milliseconds / 1000)
        const rest = seconds % 60
        return Math.floor(seconds / 60) + ":" + (rest < 10 ? "0" : "") + rest
    }

    onClosed: stopPlayback()
    onOpened: rankController.open_results()

    function outcome(row) {
        if (row.set?.length) {
            const least = row.kind === "set-bottom"
            const index = row.set.indexOf(least ? row.loser : row.winner)
            return index >= 0 ? (least ? "Least preferred " : "Preferred ") + row.titles[index] : "Skipped"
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
        return [date, outcome(row), row.undone ? "Undone" : "", files || "Scene IDs " + (row.set || [row.a, row.b]).join(", "), prediction]
            .filter(value => !!value).join("\n")
    }

    contentItem: Item {
        StackLayout {
            anchors.fill: parent
            currentIndex: results.watching ? 1 : 0
            ColumnLayout {
                spacing: 8
                TabBar {
                    id: tabs
                    Layout.fillWidth: true
                    visible: !results.auditScope
                    TabButton { text: "Rankings" }
                    TabButton { text: "Unjudged" }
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
                    Button {
                        text: "Play ranked"
                        visible: !results.showHistory && !results.showUnjudged
                        enabled: !results.rankController.busy && results.filteredRows.some(row => !!row.file_id)
                        onClicked: results.playRanked()
                    }
                    ToolButton {
                        text: "Refresh"
                        enabled: !results.rankController.busy
                        onClicked: results.rankController.open_results()
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    visible: !results.showHistory && !results.showUnjudged &&
                             typeof results.guidance.judged === "number"
                    ColumnLayout {
                        Layout.fillWidth: true
                        Label {
                            text: results.guidance.judged + " ranked · " + results.guidance.unjudged +
                                  " unjudged · " + results.guidance.provisional + " provisional"
                        }
                        Label {
                            visible: !!results.guidance.reason
                            text: results.guidance.reason || ""
                        }
                    }
                    Button {
                        text: "Inspect suggested pair"
                        visible: results.guidance.files?.length === 2
                        onClicked: results.startPlayback(results.guidance.files.map(file =>
                            [file.id, file.label]), false)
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
                                      modelData.userMatches > 0 && modelData.rank
                                        ? "#" + modelData.rank + (results.rankController.collection ? " overall" : "") + "  " + modelData.title
                                        : modelData.title
                                textFormat: Text.PlainText
                                font.weight: Font.DemiBold
                                elide: Text.ElideRight
                            }
                            Label {
                                Layout.fillWidth: true
                                text: results.showHistory ? results.details(modelData) :
                                      [
                                          results.rankController.collection && modelData.filtered_rank ? "#" + modelData.filtered_rank + " in this collection" : "",
                                          modelData.userMatches ? (modelData.userDecisions ?? modelData.userMatches) + " decisions" : "No recorded preferences",
                                          modelData.reasons?.includes("few_comparisons") ? "Few comparisons" : "",
                                          modelData.reasons?.includes("unconnected") ? "Separate comparison group" : ""
                                      ].filter(Boolean).join(" · ")
                                textFormat: Text.PlainText
                                color: "#aebac7"
                                wrapMode: Text.Wrap
                            }
                            RowLayout {
                                Layout.fillWidth: true
                                Button {
                                    visible: !results.showHistory && !!modelData.file_id
                                    text: "Play"
                                    onClicked: results.startPlayback([[modelData.file_id, modelData.title]], false)
                                }
                                Repeater {
                                    model: results.exactFiles(modelData).filter(file => results.showHistory || String(file[0]) !== String(modelData.file_id))
                                    Button {
                                        required property var modelData
                                        text: "Play #" + modelData[0]
                                        Accessible.name: "Play " + (modelData[1] || modelData[0])
                                        onClicked: results.startPlayback([modelData], false)
                                    }
                                }
                            }
                        }
                    }
                }
            }
            ColumnLayout {
                spacing: 8
                RowLayout {
                    Button { text: "Back to results"; onClicked: results.stopPlayback() }
                    Label {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        text: results.watching
                            ? (results.playbackItem.label || results.playbackRows[results.playbackIndex]?.[1] || "")
                            : ""
                    }
                    Label {
                        visible: results.ordered
                        text: (results.playbackIndex + 1) + " of " + results.playbackRows.length
                    }
                }
                Loader {
                    id: player
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    active: results.watching && !!results.playbackItem.media
                    sourceComponent: VideoPane {
                        source: results.playbackItem.media || ""
                        projection: results.playbackItem.projection || ({})
                        muted: false
                        Component.onCompleted: play()
                        onSourceChanged: if (String(source)) { recenter(); play() }
                        onEnded: {
                            const index = results.playbackIndex;
                            Qt.callLater(() => {
                                if (results.watching && results.ordered && results.playbackIndex === index)
                                    results.playAt(index + 1)
                            })
                        }
                    }
                }
                Label {
                    Layout.fillWidth: true
                    visible: results.watching && (!player.item || !!player.item.playbackError)
                    text: player.item ? player.item.playbackError : "This file is no longer available."
                    wrapMode: Text.Wrap
                }
                RowLayout {
                    Button {
                        visible: results.ordered
                        text: "Previous"
                        enabled: results.playbackIndex > 0
                        onClicked: results.playAt(results.playbackIndex - 1)
                    }
                    Button {
                        enabled: !!player.item
                        text: player.item?.playing ? "Pause" : "Play"
                        onClicked: if (player.item?.playing) player.item.pause(); else player.item?.play()
                    }
                    Slider {
                        Layout.fillWidth: true
                        enabled: !!player.item?.duration
                        to: player.item?.duration || 1
                        value: player.item?.position || 0
                        Accessible.name: "Playback position"
                        onMoved: player.item?.seek(value)
                    }
                    Label { text: results.stamp(player.item?.position || 0) + " / " + results.stamp(player.item?.duration || 0) }
                    Button {
                        visible: results.ordered
                        text: "Next"
                        enabled: results.playbackIndex + 1 < results.playbackRows.length
                        onClicked: results.playAt(results.playbackIndex + 1)
                    }
                }
            }
        }
    }
}
