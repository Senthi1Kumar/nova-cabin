import QtQuick
import ".."

Item {
    id: root
    property var face: ({})
    property bool consent: false
    readonly property string stage: root.face.stage || ""
    readonly property bool busy: !!root.face.busy
    property string editing: ""
    property int intervalMin: 10

    function agree() {
        assistant.actionTriggered("driver_consent", ({ "kind": "face", "value": true }))
    }

    function enroll(name) {
        if (!root.consent)
            return
        assistant.actionTriggered("driver_face_start", ({ "name": String(name || "") }))
    }

    function pickInterval(minutes) {
        var n = minutes | 0
        if (n !== 5 && n !== 10 && n !== 15)
            return
        root.intervalMin = n
        assistant.actionTriggered("presence_interval", ({ "minutes": n }))
    }

    Flickable {
        anchors.fill: parent
        contentHeight: col.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        visible: root.stage !== "capturing"

        Column {
            id: col
            width: parent.width
            spacing: 16
            Row {
                spacing: 12
                FaceGlyph {
                    size: 40
                    scanning: root.busy
                    anchors.verticalCenter: parent.verticalCenter
                }
                Text {
                    text: "Face ID"
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsLead
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
            Text {
                width: parent.width
                wrapMode: Text.WordWrap
                color: (root.face.degraded || root.stage === "failed") ? Theme.alert : Theme.textDim
                font.family: Theme.family
                font.pixelSize: Theme.fsBody
                text: root.face.message || "Enroll a face for payments, or manage the saved profiles."
            }

            // a capture or a finished operation
            Row {
                spacing: 14
                visible: root.busy || root.stage === "done" || root.stage === "failed" || root.stage === "link_confirm"
                PillButton {
                    text: root.busy || root.stage === "link_confirm" ? "Cancel" : "OK"
                    onClicked: assistant.actionTriggered("driver_face_dismiss", ({}))
                }
            }

            PillButton {
                visible: !!root.face.degraded
                text: "Check camera"
                onClicked: assistant.actionTriggered("driver_tab", ({ "tab": "face" }))
            }

            Repeater {
                model: root.face.profiles || []
                delegate: Rectangle {
                    id: card
                    required property var modelData
                    readonly property bool isSelected: modelData.id === root.face.selected
                    readonly property bool isEditing: root.editing === modelData.id
                    width: col.width
                    height: 96
                    radius: Theme.radiusInset
                    color: Qt.rgba(1, 1, 1, 0.05)
                    border.width: 1
                    border.color: isSelected ? Theme.action : Theme.hairline

                    Row {
                        anchors.fill: parent
                        anchors.margins: 16
                        spacing: 14
                        Column {
                            width: 300
                            anchors.verticalCenter: parent.verticalCenter
                            visible: !card.isEditing
                            Text {
                                text: modelData.name || "Unnamed"
                                color: Theme.text
                                font.family: Theme.family
                                font.pixelSize: Theme.fsBody
                                elide: Text.ElideRight
                                width: parent.width
                            }
                            Text {
                                text: (card.isSelected ? "In use" : "Saved") + (modelData.linked ? " · linked" : "") + " · " + modelData.role
                                color: card.isSelected ? Theme.ok : Theme.textFaint
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption
                            }
                        }
                        DriverField {
                            id: renameField
                            visible: card.isEditing
                            width: 300
                            maximumLength: 32
                            text: modelData.name
                            anchors.verticalCenter: parent.verticalCenter
                            onAccepted: saveBtn.clicked()
                        }
                        PillButton {
                            visible: !card.isEditing && !card.isSelected
                            text: "Use"
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: assistant.actionTriggered("driver_face_select", ({ "profile_id": modelData.id }))
                        }
                        PillButton {
                            visible: !card.isEditing
                            text: "Rename"
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: { root.editing = modelData.id; renameField.focusInput() }
                        }
                        PillButton {
                            visible: !card.isEditing
                            text: "Re-enroll"
                            enabled: root.consent && !root.busy
                            opacity: enabled ? 1 : 0.4
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: assistant.actionTriggered("driver_face_start", ({ "profile_id": modelData.id, "name": modelData.name }))
                        }
                        PillButton {
                            visible: !card.isEditing
                            text: "Delete"
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: assistant.actionTriggered("driver_face_delete", ({ "profile_id": modelData.id }))
                        }
                        PillButton {
                            id: saveBtn
                            visible: card.isEditing
                            text: "Save"
                            primary: true
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: {
                                assistant.actionTriggered("driver_face_rename", ({ "profile_id": modelData.id, "name": renameField.text }))
                                root.editing = ""
                            }
                        }
                        PillButton {
                            visible: card.isEditing
                            text: "Cancel"
                            anchors.verticalCenter: parent.verticalCenter
                            onClicked: root.editing = ""
                        }
                    }
                }
            }

            Column {
                visible: !root.consent
                width: parent.width
                spacing: 10
                Text {
                    objectName: "consentStored"
                    width: parent.width
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    text: "Stored: a face template, on the F455 only."
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                }
                Text {
                    objectName: "consentPurpose"
                    width: parent.width
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    text: "Used for: sign-in, payments, and presence."
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                }
                Text {
                    objectName: "consentRetention"
                    width: parent.width
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    text: "Kept until the profile is deleted, or for 1 year unused."
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                }
                Text {
                    objectName: "consentDelete"
                    width: parent.width
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    text: "Delete: remove the profile on this page. The template goes with it."
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                }
                PillButton {
                    objectName: "consentAgree"
                    text: "I agree"
                    primary: true
                    onClicked: root.agree()
                }
            }
            Text {
                width: parent.width
                textFormat: Text.PlainText
                text: "Presence re-check"
                color: Theme.textDim
                font.family: Theme.family
                font.pixelSize: Theme.fsCaption
            }
            Row {
                spacing: 12
                Repeater {
                    model: [5, 10, 15]
                    PillButton {
                        required property int modelData
                        objectName: "intervalBtn_" + modelData
                        text: modelData + " min"
                        primary: root.intervalMin === modelData
                        onClicked: root.pickInterval(modelData)
                    }
                }
            }
            Row {
                spacing: 14
                DriverField {
                    id: newName
                    width: 380
                    placeholder: "Name for the new profile"
                    maximumLength: 32
                    onAccepted: enrollBtn.clicked()
                }
                PillButton {
                    id: enrollBtn
                    text: "Enroll new face"
                    primary: true
                    enabled: root.consent && !root.busy && !root.face.degraded && !root.face.full && newName.text.trim() !== ""
                    opacity: enabled ? 1 : 0.4
                    onClicked: root.enroll(newName.text)
                }
            }
        }
    }

    Item {
        anchors.fill: parent
        visible: root.stage === "capturing"
        z: 5
        Column {
            anchors.centerIn: parent
            spacing: 18
            width: 320
            FaceGlyph {
                width: 72
                height: 72
                size: 72
                scanning: true
                anchors.horizontalCenter: parent.horizontalCenter
            }
            Item {
                width: 280; height: 280
                anchors.horizontalCenter: parent.horizontalCenter
                FaceSurface { anchors.fill: parent }
                Rectangle {
                    anchors.fill: parent
                    radius: 22
                    color: "transparent"
                    border.width: 3
                    border.color: "#FFFFFF"
                }
            }
            Text {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: "Look at the camera"
                color: Theme.text
                font.family: Theme.family
                font.pixelSize: Theme.fsLead
            }
            Text {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                text: "Keep one face in view until enrollment finishes."
                color: Theme.textDim
                font.family: Theme.family
                font.pixelSize: Theme.fsBody
            }
            PillButton {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "Cancel"
                onClicked: assistant.actionTriggered("driver_face_dismiss", ({}))
            }
        }
    }
}
