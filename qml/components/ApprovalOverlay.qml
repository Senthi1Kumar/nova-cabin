import QtQuick
import ".."

// Human-in-the-loop (LangGraph interrupt_on) confirmation overlay.
Item {
    id: root
    readonly property var req: assistant.approval || ({})

    Rectangle {
        anchors.fill: parent
        color: Qt.rgba(0.02, 0.03, 0.08, 0.78)
        MouseArea { anchors.fill: parent }
    }

    GlassPanel {
        anchors.centerIn: parent
        width: 820; height: 340
        topTint: Qt.rgba(0.22, 0.26, 0.56, 0.94)
        bottomTint: Qt.rgba(0.08, 0.11, 0.27, 0.96)
        borderColor: Theme.action

        Column {
            anchors.fill: parent; anchors.margins: 36; spacing: 20

            Text {
                text: root.req.title || "Confirm Action"
                font.family: Theme.familyDisplay; font.pixelSize: 30; font.weight: Font.DemiBold
                color: Theme.text
            }
            Text {
                width: parent.width; wrapMode: Text.WordWrap
                text: root.req.summary || "Approve this sensitive action?"
                font.family: Theme.family; font.pixelSize: Theme.fsBody
                color: Theme.textDim
            }
            Text {
                text: root.req.authRequired === "face"
                      ? "Step-up verification (DriveAuth Face / Voice ID) follows confirmation."
                      : "Say yes/cancel or choose below."
                font.family: Theme.family; font.pixelSize: Theme.fsCaption
                color: Theme.action
            }
            Row {
                spacing: 24
                PillButton {
                    primary: true; text: "Approve"
                    onClicked: assistant.respondApproval(String(root.req.id || ""), "approve")
                }
                PillButton {
                    text: "Decline"
                    onClicked: assistant.respondApproval(String(root.req.id || ""), "reject")
                }
            }
        }
    }
}
