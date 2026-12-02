import QtQuick
import ".."

// Compact live Deep Agents orchestration progress strip (collapses to 1 line while driving).
Item {
    id: root
    readonly property var run: assistant.agentRun || ({})
    readonly property bool driving: assistant.isDriving
    readonly property var todos: run.todos || []
    readonly property var subagents: run.subagents || []
    implicitHeight: driving ? 62 : Math.min(210, 74 + Math.min(todos.length, 3) * 34)

    GlassPanel {
        anchors.fill: parent
        radius: Theme.radiusInset
        topTint: Qt.rgba(0.18, 0.24, 0.52, 0.72)
        bottomTint: Qt.rgba(0.08, 0.11, 0.25, 0.78)

        Item {
            anchors.fill: parent
            anchors.margins: 14

            Row {
                id: head
                anchors.left: parent.left
                anchors.right: cancelBtn.left
                anchors.rightMargin: 12
                spacing: 12
                height: 34

                Rectangle {
                    width: 10; height: 10; radius: 5
                    anchors.verticalCenter: parent.verticalCenter
                    color: Theme.accentCyan
                }
                Text {
                    anchors.verticalCenter: parent.verticalCenter
                    text: (root.run.phase || "Coordinating")
                    font.family: Theme.family; font.pixelSize: Theme.fsCaption; font.weight: Font.DemiBold
                    color: Theme.text; elide: Text.ElideRight
                }
                Repeater {
                    model: root.driving ? [] : root.subagents.slice(0, 4)
                    Rectangle {
                        anchors.verticalCenter: parent.verticalCenter
                        height: 28; radius: 14
                        width: chipTxt.implicitWidth + 20
                        color: Qt.rgba(0.48, 0.53, 1.0, 0.18)
                        border.width: 1; border.color: Theme.hairlineHi
                        Text {
                            id: chipTxt
                            anchors.centerIn: parent
                            text: modelData.name + " · " + (modelData.status || "active")
                            font.family: Theme.family; font.pixelSize: 15
                            color: Theme.textDim
                        }
                    }
                }
            }

            PillButton {
                id: cancelBtn
                anchors.right: parent.right
                anchors.top: parent.top
                height: 44
                text: "Stop"
                visible: Boolean(root.run.canCancel)
                onClicked: assistant.cancelDeepRun()
            }

            Column {
                visible: !root.driving && root.todos.length > 0
                anchors.top: head.bottom; anchors.topMargin: 8
                anchors.left: parent.left; anchors.right: parent.right
                spacing: 6
                Repeater {
                    model: root.todos.slice(0, 3)
                    Row {
                        spacing: 10
                        Text {
                            text: modelData.status === "completed" ? "✓" : modelData.status === "in_progress" ? "▸" : "•"
                            font.pixelSize: 18
                            color: modelData.status === "completed" ? Theme.ok : modelData.status === "in_progress" ? Theme.action : Theme.textFaint
                        }
                        Text {
                            text: modelData.content || ""
                            font.family: Theme.family; font.pixelSize: 18
                            color: modelData.status === "completed" ? Theme.textDim : Theme.text
                            elide: Text.ElideRight; width: 920
                        }
                    }
                }
            }
        }
    }
}
