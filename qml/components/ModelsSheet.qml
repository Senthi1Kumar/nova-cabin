import QtQuick
import ".."

// Provider rows are read from the running assistant. The model list is the only control,
// and it is applied on the next turn. Speech recognition and the wake word are display only.
Item {
    id: root
    property var models: ({})

    function choose(model) {
        assistant.actionTriggered("driver_model_select", ({ "model": model }))
    }

    Flickable {
        anchors.fill: parent
        contentHeight: col.implicitHeight
        clip: true
        Column {
            id: col
            width: parent.width
            spacing: 14

            Repeater {
                model: [
                    { "key": "llm", "label": "LLM" },
                    { "key": "stt", "label": "STT" },
                    { "key": "tts", "label": "TTS" }
                ]
                delegate: Row {
                    required property var modelData
                    width: col.width
                    height: 64
                    spacing: 16
                    Text {
                        width: 88
                        text: modelData.label
                        textFormat: Text.PlainText
                        color: Theme.textDim
                        font.family: Theme.family
                        font.pixelSize: Theme.fsBody
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    Text {
                        objectName: "prov_" + modelData.key
                        width: parent.width - 104
                        text: (assistant && assistant.providers && assistant.providers[modelData.key])
                              ? assistant.providers[modelData.key] : "—"
                        textFormat: Text.PlainText
                        color: Theme.text
                        font.family: Theme.family
                        font.pixelSize: Theme.fsBody
                        elide: Text.ElideRight
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }
            }

            Row {
                width: parent.width
                height: 64
                spacing: 16
                Text {
                    width: 220
                    text: "Speech recognition"
                    textFormat: Text.PlainText
                    color: Theme.textDim
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                    anchors.verticalCenter: parent.verticalCenter
                }
                Text {
                    objectName: "asrValue"
                    text: (root.models && root.models.stt_provider) ? root.models.stt_provider : "—"
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
            Row {
                width: parent.width
                height: 64
                spacing: 16
                Text {
                    width: 220
                    text: "Wake word"
                    textFormat: Text.PlainText
                    color: Theme.textDim
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                    anchors.verticalCenter: parent.verticalCenter
                }
                Text {
                    objectName: "wakeValue"
                    text: (root.models && root.models.wake) ? root.models.wake : "Off"
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                    anchors.verticalCenter: parent.verticalCenter
                }
            }

            Text {
                text: "Model"
                textFormat: Text.PlainText
                color: Theme.textDim
                font.family: Theme.family
                font.pixelSize: Theme.fsCaption
            }
            Repeater {
                model: (root.models && root.models.choices) ? root.models.choices : []
                delegate: PillButton {
                    required property string modelData
                    required property int index
                    objectName: "modelBtn_" + index
                    text: modelData
                    primary: root.models && root.models.current === modelData
                    onClicked: root.choose(modelData)
                }
            }
        }
    }
}
