import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: review
    required property var rankController
    required property real u

    title: "Review copies"
    modal: true
    closePolicy: rankController.busy ? Popup.NoAutoClose : Popup.CloseOnEscape
    onClosed: rankController.close_copies()

    readonly property var copyPair: rankController.copy_pair
    readonly property bool hasPair: !!right.info.key
    readonly property bool suspected: hasPair && left.info.scene_id !== right.info.scene_id
    property bool leftAudio: true
    property bool generationRequested: false

    function show(preferred) {
        leftAudio = true
        generationRequested = false
        open()
        rankController.open_copies(preferred)
    }

    function choose(action, side, leftKey = left.identity, rightKey = right.identity) {
        rankController.choose_copy(action, side, leftKey, rightKey)
    }

    header: ColumnLayout {
        spacing: Math.round(5 * review.u)
        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Math.round(10 * review.u)
            Label {
                Layout.fillWidth: true
                text: review.suspected ? "Possible duplicate" : "Review copies"
                font.bold: true
                font.pixelSize: Math.round(19 * review.u)
            }
            Label { text: review.rankController.copy_coverage }
            CompareButton {
                u: review.u
                text: "Generate missing"
                visible: review.rankController.copy_need_fingerprints
                enabled: !review.rankController.busy && !review.generationRequested
                onClicked: {
                    review.generationRequested = true
                    review.rankController.generate_copy_fingerprints()
                }
            }
            CompareButton {
                u: review.u
                text: "Close"
                enabled: !review.rankController.busy
                onClicked: review.close()
            }
        }
        Label {
            Layout.leftMargin: Math.round(10 * review.u)
            visible: !!text
            text: review.rankController.busy ? "Checking Stash…"
                : review.rankController.failed ? review.rankController.message
                : review.rankController.copy_message
        }
    }

    contentItem: ColumnLayout {
        spacing: Math.round(8 * review.u)

        Label {
            Layout.fillWidth: true
            visible: review.hasPair
            wrapMode: Text.Wrap
            text: review.suspected
                ? "Check that both files contain the same scene. Confirming groups them in Stash under the selected scene."
                : "Choose the primary copy, or hold Delete on the redundant file to remove it."
        }
        Label {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: !review.hasPair && !review.rankController.busy && !review.rankController.failed
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            text: "No more copies to review in this collection"
        }
        RowLayout {
            visible: review.hasPair
            Layout.fillWidth: true
            Layout.fillHeight: true

            ItemPane {
                id: left
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: 1
                rankController: review.rankController
                info: review.copyPair[0] || ({})
                side: "leftCopy"
                u: review.u
                active: review.leftAudio
                focused: false
                previewOnly: true
                copyOnly: true
                muted: !review.leftAudio
                onActivated: review.leftAudio = true
                onSeekRequested: (fraction, playing) => right.seekLinked(fraction, playing)
            }
            ItemPane {
                id: right
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: 1
                rankController: review.rankController
                info: review.copyPair[1] || ({})
                side: "rightCopy"
                u: review.u
                active: !review.leftAudio
                focused: false
                previewOnly: true
                copyOnly: true
                muted: review.leftAudio
                onActivated: review.leftAudio = false
                onSeekRequested: (fraction, playing) => left.seekLinked(fraction, playing)
            }
        }

        RowLayout {
            Layout.fillWidth: true
            visible: review.hasPair
            enabled: !review.rankController.busy

            CompareButton {
                u: review.u
                text: review.suspected ? "Confirm, keep left scene" : "Keep this version · left"
                onClicked: review.choose(review.suspected ? "merge" : "keep", 0)
            }
            HoldButton {
                u: review.u
                visible: !review.suspected
                text: "Delete left · " + (left.info.size_label || "")
                ToolTip.visible: hovered
                ToolTip.text: left.info.label || ""
                property string leftKey
                property string rightKey
                onHoldStarted: { leftKey = left.identity; rightKey = right.identity }
                onHeld: review.choose("delete", 1, leftKey, rightKey)
            }
            Item { Layout.fillWidth: true }
            CompareButton {
                u: review.u
                text: review.suspected ? "Dismiss match" : "Keep both"
                onClicked: review.choose(review.suspected ? "dismiss" : "both", 0)
            }
            CompareButton { u: review.u; text: "Next group"; onClicked: review.choose("next", 0) }
            Item { Layout.fillWidth: true }
            HoldButton {
                u: review.u
                visible: !review.suspected
                text: "Delete right · " + (right.info.size_label || "")
                ToolTip.visible: hovered
                ToolTip.text: right.info.label || ""
                property string leftKey
                property string rightKey
                onHoldStarted: { leftKey = left.identity; rightKey = right.identity }
                onHeld: review.choose("delete", 0, leftKey, rightKey)
            }
            CompareButton {
                u: review.u
                text: review.suspected ? "Confirm, keep right scene" : "Keep this version · right"
                onClicked: review.choose(review.suspected ? "merge" : "keep", 1)
            }
        }
    }
}
