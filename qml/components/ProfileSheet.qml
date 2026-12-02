import QtQuick
import ".."

// Profiles: name, role and the phone number that receives one-time codes. Name edits are plain; changing the
// number, the driver or removing a profile that has a number runs the Face ID gate on the backend.
Item {
    id: root
    property var profile: ({})
    property string selectedId: ""      // "" = a profile that has not been saved yet
    property bool adding: false
    property string newRole: "passenger"
    property bool confirmRemove: false
    property bool confirmGoogleOff: false

    readonly property var items: (root.profile && root.profile.items) || []
    readonly property var faces: (root.profile && root.profile.faces) || []
    readonly property int chipHeight: 64
    readonly property var change: (root.profile && root.profile.change) || ({ "stage": "idle" })
    readonly property string stage: root.change.stage || "idle"
    readonly property bool gating: root.stage !== "idle"
    readonly property var current: {
        for (let i = 0; i < root.items.length; ++i)
            if (root.items[i].id === root.selectedId) return root.items[i]
        return null
    }
    readonly property bool isNew: root.current === null
    readonly property var google: (root.current && root.current.google && root.current.google.available !== false)
                                  ? root.current.google : null
    readonly property string role: root.current ? root.current.role : root.newRole
    readonly property bool hasDriver: {
        for (let i = 0; i < root.items.length; ++i)
            if (root.items[i].role === "driver") return true
        return false
    }
    readonly property string phoneText: phonePad.value
    // Mirrors normalise_phone: "+", then 8-15 digits, first digit not 0.
    readonly property bool phoneValid: /^\+[1-9][0-9]{7,14}$/.test(root.phoneText)
    readonly property bool canVerify: root.phoneValid && !root.isNew && (root.stage === "idle" || root.stage === "review")
    readonly property bool codeReady: codePad.value.length === 6

    function plainTexts() {
        const out = []
        function walk(it) {
            if (!it) return
            if (it.visible === false) return
            if (it.text) out.push(String(it.text))
            const kids = it.children || []
            for (let i = 0; i < kids.length; ++i) walk(kids[i])
        }
        walk(root)
        return out.join("\n")
    }

    function slug(name) {
        let s = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32)
        if (s === "") s = "profile"
        let id = s
        let n = 2
        function taken(x) {
            for (let i = 0; i < root.items.length; ++i) if (root.items[i].id === x) return true
            return false
        }
        while (taken(id)) { id = s.slice(0, 29) + "-" + n; n += 1 }
        return id
    }
    function group(raw) {
        const s = String(raw || "")
        if (s.length === 0) return ""
        const d = s.replace(/[^0-9]/g, "")
        if (s[0] !== "+") return d
        const cc = (d[0] === "1" || d[0] === "7") ? 1 : 2
        let out = "+" + d.slice(0, cc)
        let rest = d.slice(cc)
        while (rest.length > 0) { out += " " + rest.slice(0, 5); rest = rest.slice(5) }
        return out
    }
    function select(id) {
        root.selectedId = id
        root.adding = false
        root.confirmRemove = false
        root.confirmGoogleOff = false
        phonePad.clear()
        codePad.clear()
        nameField.text = root.nameOf(id)
    }
    function nameOf(id) {
        for (let i = 0; i < root.items.length; ++i)
            if (root.items[i].id === id) return root.items[i].name
        return ""
    }
    function beginAdd() {
        root.selectedId = ""
        root.adding = true
        root.confirmRemove = false
        root.newRole = root.hasDriver ? "passenger" : "driver"
        phonePad.clear()
        codePad.clear()
        nameField.text = ""
        nameField.focusInput()
    }
    function saveName() {
        const name = nameField.text.trim()
        if (name === "") return
        const id = root.isNew ? root.slug(name) : root.selectedId
        assistant.actionTriggered("driver_profile_save", ({ "id": id, "name": name, "role": root.role }))
        if (root.isNew) { root.selectedId = id; root.adding = false }
    }
    function chooseRole(r) {
        if (r === root.role) return
        if (root.isNew) { root.newRole = r; return }
        if (r === "driver") assistant.actionTriggered("driver_profile_make_driver", ({ "id": root.selectedId }))
        else assistant.actionTriggered("driver_profile_save", ({ "id": root.selectedId, "name": root.current.name, "role": r }))
    }
    function submitPhone() {
        if (!root.canVerify) return
        assistant.actionTriggered("driver_phone_submit", ({ "id": root.selectedId, "phone": root.phoneText }))
    }
    function linkedElsewhere(faceId) {
        for (let i = 0; i < root.items.length; ++i)
            if (root.items[i].id !== root.selectedId && root.items[i].face_id === faceId) return true
        return false
    }
    function linkFace(faceId) {
        if (root.isNew || root.gating || root.linkedElsewhere(faceId)) return
        assistant.actionTriggered("driver_profile_link_face", ({ "id": root.selectedId, "face_id": faceId }))
    }
    function unlinkFace() {
        if (root.isNew || root.gating || !root.current || !root.current.face_id || root.current.face_missing) return
        assistant.actionTriggered("driver_profile_unlink_face", ({ "id": root.selectedId }))
    }
    onStageChanged: {
        if (root.stage === "done" || root.stage === "cancelled") phonePad.clear()
    }
    Timer {
        id: doneTimer
        objectName: "doneTimer"
        interval: 3000
        running: root.stage === "done"
        onTriggered: if (root.stage === "done") root.cancelChange()
    }
    function submitCode() {
        if (!root.codeReady) return
        assistant.actionTriggered("driver_phone_code", ({ "code": codePad.value }))
        codePad.clear()
    }
    function cancelChange() {
        assistant.actionTriggered("driver_phone_cancel", ({}))
        codePad.clear()
    }
    onItemsChanged: {
        if (root.selectedId === "" && !root.adding && root.items.length > 0) root.select(root.items[0].id)
        else if (!root.adding && nameField.text === "") nameField.text = root.nameOf(root.selectedId)
    }
    Component.onCompleted: if (root.items.length > 0) root.select(root.items[0].id)

    // ── left: profile list ─────────────────────────────────────
    Column {
        id: listCol
        x: 0; y: 0
        width: 520
        height: parent.height
        spacing: 12
        Text {
            text: "Profiles"
            textFormat: Text.PlainText
            color: Theme.text
            font.family: Theme.family
            font.pixelSize: Theme.fsLead
        }
        Flickable {
            width: parent.width
            height: parent.height - 64 - 12 - 40
            contentHeight: rows.implicitHeight
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            Column {
                id: rows
                width: parent.width
                spacing: 12
                Repeater {
                    model: root.items
                    delegate: Rectangle {
                        id: row
                        required property var modelData
                        readonly property bool active: !root.adding && root.selectedId === modelData.id
                        width: rows.width
                        height: 118
                        radius: Theme.radiusInset
                        color: active ? Qt.rgba(1, 1, 1, 0.10) : Qt.rgba(1, 1, 1, 0.05)
                        border.width: active ? 1.5 : 1
                        border.color: active ? Theme.hairlineHi : Theme.hairline
                        Column {
                            anchors.fill: parent
                            anchors.margins: 14
                            spacing: 2
                            Row {
                                spacing: 12
                                Text {
                                    width: Math.min(implicitWidth, 290)
                                    elide: Text.ElideRight
                                    text: modelData.name
                                    textFormat: Text.PlainText
                                    color: Theme.text
                                    font.family: Theme.family
                                    font.pixelSize: Theme.fsBody
                                    anchors.verticalCenter: parent.verticalCenter
                                }
                                Rectangle {
                                    height: 30
                                    width: chip.implicitWidth + 24
                                    radius: 15
                                    color: Qt.rgba(0.49, 0.53, 1.0, 0.18)
                                    anchors.verticalCenter: parent.verticalCenter
                                    Text {
                                        id: chip
                                        anchors.centerIn: parent
                                        text: modelData.role === "driver" ? "Driver" : "Passenger"
                                        textFormat: Text.PlainText
                                        color: Theme.textDim
                                        font.family: Theme.family
                                        font.pixelSize: Theme.fsCaption - 2
                                    }
                                }
                            }
                            Text {
                                text: modelData.phone_masked ? modelData.phone_masked : "No number"
                                textFormat: Text.PlainText
                                color: Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption
                            }
                            Text {
                                text: modelData.face_linked ? "Face linked" : "No face linked"
                                textFormat: Text.PlainText
                                color: modelData.face_linked ? Theme.ok : Theme.textFaint
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption - 2
                            }
                        }
                        MouseArea { anchors.fill: parent; onClicked: root.select(modelData.id) }
                    }
                }
            }
        }
        PillButton {
            width: parent.width
            text: "Add profile"
            enabled: !root.gating
            onClicked: root.beginAdd()
        }
    }

    // ── right: editor ──────────────────────────────────────────
    Flickable {
        id: editor
        x: 520 + 28
        y: 0
        width: parent.width - x
        height: parent.height
        contentHeight: Math.max(height, edit.implicitHeight)
        clip: true
        boundsBehavior: Flickable.StopAtBounds

        Row {
            id: edit
            width: parent.width
            spacing: 36

            Column {
                id: controls
                width: parent.width - pads.width - edit.spacing
                spacing: 14

                Text {
                    text: root.isNew ? "New profile" : "Edit profile"
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: Theme.fsLead
                }
                Row {
                    spacing: 12
                    DriverField {
                        id: nameField
                        width: controls.width - saveBtn.width - 12
                        placeholder: "Name"
                        maximumLength: 40
                        enabled: !root.gating
                        onAccepted: root.saveName()
                    }
                    PillButton {
                        id: saveBtn
                        objectName: "saveBtn"
                        text: "Save"
                        enabled: nameField.text.trim() !== "" && !root.gating
                        onClicked: root.saveName()
                    }
                }
                Row {
                    id: seg
                    spacing: 0
                    Repeater {
                        model: [{ "k": "driver", "t": "Driver" }, { "k": "passenger", "t": "Passenger" }]
                        delegate: Rectangle {
                            required property var modelData
                            readonly property bool on: root.role === modelData.k
                            width: 200
                            height: 64
                            radius: 32
                            color: on ? Qt.rgba(0.49, 0.53, 1.0, 0.34) : Qt.rgba(1, 1, 1, 0.06)
                            border.width: 1
                            border.color: on ? Theme.accent : Theme.hairline
                            opacity: root.gating ? 0.45 : 1
                            Text {
                                anchors.centerIn: parent
                                text: modelData.t
                                textFormat: Text.PlainText
                                color: parent.on ? Theme.text : Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsBody
                            }
                            MouseArea {
                                anchors.fill: parent
                                enabled: !root.gating
                                onClicked: root.chooseRole(modelData.k)
                            }
                        }
                    }
                }
                Text {
                    width: parent.width
                    wrapMode: Text.WordWrap
                    visible: !root.isNew
                    text: "Making a profile the driver needs Face ID."
                    textFormat: Text.PlainText
                    color: Theme.textFaint
                    font.family: Theme.family
                    font.pixelSize: Theme.fsCaption
                }

                // face link
                Text {
                    objectName: "faceRowText"
                    width: parent.width
                    visible: !root.isNew
                    wrapMode: Text.WordWrap
                    text: !root.current ? ""
                          : root.current.face_id ? "Face: " + (root.current.face_name || root.current.face_id)
                                                 : "No face linked"
                    textFormat: Text.PlainText
                    color: root.current && root.current.face_id ? Theme.ok : Theme.textDim
                    font.family: Theme.family
                    font.pixelSize: Theme.fsBody
                }
                Text {
                    objectName: "faceMissingText"
                    width: parent.width
                    visible: !root.isNew && !!root.current && root.current.face_missing === true
                    wrapMode: Text.WordWrap
                    text: "Linked face is missing — re-enroll it in the Face tab with the same name, or remove the profile"
                    textFormat: Text.PlainText
                    color: Theme.alert
                    font.family: Theme.family
                    font.pixelSize: Theme.fsCaption
                }
                Rectangle {
                    objectName: "unlinkBtn"
                    visible: !root.isNew && !!root.current && !!root.current.face_id && root.current.face_missing !== true
                             && (root.stage === "idle" || root.stage === "review")
                    width: Math.max(160, unlinkText.implicitWidth + 40)
                    height: root.chipHeight
                    radius: height / 2
                    color: Qt.rgba(1, 1, 1, 0.06)
                    border.width: 1
                    border.color: Theme.hairline
                    Text {
                        id: unlinkText
                        anchors.centerIn: parent
                        text: "Unlink"
                        textFormat: Text.PlainText
                        color: Theme.text
                        font.family: Theme.family
                        font.pixelSize: Theme.fsBody
                    }
                    MouseArea { anchors.fill: parent; onClicked: root.unlinkFace() }
                }
                Text {
                    width: parent.width
                    visible: !root.isNew && root.faces.length === 0
                    wrapMode: Text.WordWrap
                    text: "Enroll a face in the Face tab first"
                    textFormat: Text.PlainText
                    color: Theme.textFaint
                    font.family: Theme.family
                    font.pixelSize: Theme.fsCaption
                }
                Flow {
                    width: parent.width
                    spacing: 10
                    visible: !root.isNew && (root.stage === "idle" || root.stage === "review")
                    Repeater {
                        model: root.faces
                        delegate: Rectangle {
                            required property var modelData
                            readonly property bool on: root.current !== null && root.current.face_id === modelData.id
                            readonly property bool taken: root.linkedElsewhere(modelData.id)
                            width: Math.max(160, chipText.implicitWidth + 40)
                            height: root.chipHeight
                            radius: height / 2
                            color: on ? Qt.rgba(0.49, 0.53, 1.0, 0.34) : Qt.rgba(1, 1, 1, 0.06)
                            border.width: 1
                            border.color: on ? Theme.accent : Theme.hairline
                            opacity: taken ? 0.45 : 1
                            Text {
                                id: chipText
                                anchors.centerIn: parent
                                text: modelData.name || modelData.id
                                textFormat: Text.PlainText
                                color: parent.on ? Theme.text : Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsBody
                            }
                            MouseArea {
                                anchors.fill: parent
                                onClicked: root.linkFace(modelData.id)
                            }
                        }
                    }
                }

                // phone display (typed number only while editing; a saved number is only ever masked)
                Rectangle {
                    width: parent.width
                    height: 76
                    radius: Theme.radiusInset
                    color: Qt.rgba(0.07, 0.09, 0.22, 0.95)
                    border.width: 1.5
                    border.color: root.phoneText !== "" && !root.phoneValid ? Theme.hairline : Theme.hairlineHi
                    visible: root.stage === "idle" || root.stage === "review"
                    Text {
                        objectName: "phoneDisplay"
                        anchors.left: parent.left
                        anchors.leftMargin: 24
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.phoneText !== "" ? root.group(root.phoneText) : "Phone number for codes"
                        textFormat: Text.PlainText
                        color: root.phoneText !== "" ? Theme.text : Theme.textFaint
                        font.family: Theme.family
                        font.pixelSize: 34
                        font.features: { "tnum": 1 }
                    }
                }
                Text {
                    width: parent.width
                    wrapMode: Text.WordWrap
                    visible: root.stage === "idle" || root.stage === "review"
                    text: root.isNew ? "Save the profile first, then add a number."
                          : (root.current && root.current.phone_masked ? "Saved number " + root.current.phone_masked
                                                                       : "No number saved")
                    textFormat: Text.PlainText
                    color: Theme.textDim
                    font.family: Theme.family
                    font.pixelSize: Theme.fsCaption
                }
                Text {
                    width: parent.width
                    wrapMode: Text.WordWrap
                    visible: (root.stage === "idle" || root.stage === "review") && root.phoneText !== "" && !root.phoneValid
                    text: "Start with + and the country code, then 8 to 15 digits."
                    textFormat: Text.PlainText
                    color: Theme.textFaint
                    font.family: Theme.family
                    font.pixelSize: Theme.fsCaption
                }
                PillButton {
                    objectName: "verifyBtn"
                    visible: root.stage === "idle" || root.stage === "review"
                    primary: true
                    text: "Verify with Face ID & save"
                    enabled: root.canVerify
                    onClicked: root.submitPhone()
                }

                // gate status
                Rectangle {
                    id: gate
                    width: parent.width
                    visible: root.gating
                    height: gateCol.implicitHeight + 36
                    radius: Theme.radiusInset
                    color: Qt.rgba(1, 1, 1, 0.05)
                    border.width: 1
                    border.color: root.stage === "review" || root.stage === "cancelled" ? Theme.alert : Theme.hairlineHi
                    Column {
                        id: gateCol
                        x: 18; y: 18
                        width: parent.width - 36
                        spacing: 12
                        Text {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            text: root.change.op === "driver" ? "Changing the driver"
                                  : root.change.op === "link" ? "Linking a face"
                                  : root.change.op === "unlink" ? "Unlinking the face"
                                  : root.change.op === "face_delete" ? "Deleting the face"
                                  : root.change.op === "remove" ? "Removing the profile"
                                  : "Changing the phone number"
                            textFormat: Text.PlainText
                            color: Theme.text
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        Text {
                            width: parent.width
                            visible: root.change.sim === true
                            wrapMode: Text.WordWrap
                            text: "Simulated check — not a real Face ID"
                            textFormat: Text.PlainText
                            color: Theme.alert
                            font.family: Theme.family
                            font.pixelSize: Theme.fsCaption + 2
                        }
                        Text {
                            width: parent.width
                            visible: root.stage === "face"
                            wrapMode: Text.WordWrap
                            text: "Look at the camera"
                            textFormat: Text.PlainText
                            color: Theme.text
                            font.family: Theme.family
                            font.pixelSize: Theme.fsLead
                        }
                        Item {
                            width: 240; height: 240
                            visible: root.stage === "face"
                            FaceSurface { anchors.fill: parent; visible: root.stage === "face" }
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
                            visible: root.stage === "face" && (root.change.caption || "") !== ""
                            wrapMode: Text.WordWrap
                            text: root.change.caption || ""
                            textFormat: Text.PlainText
                            color: Theme.textDim
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        Text {
                            width: parent.width
                            visible: root.stage === "code"
                            wrapMode: Text.WordWrap
                            text: root.change.message || "Enter the 6-digit code we sent"
                            textFormat: Text.PlainText
                            color: Theme.text
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        Text {
                            width: parent.width
                            visible: root.stage === "code" && (root.change.phone_masked || "") !== ""
                            wrapMode: Text.WordWrap
                            text: "Sent to " + (root.change.phone_masked || "")
                            textFormat: Text.PlainText
                            color: Theme.textDim
                            font.family: Theme.family
                            font.pixelSize: Theme.fsCaption
                        }
                        Text {
                            objectName: "codeDisplay"
                            visible: root.stage === "code"
                            text: codePad.value !== "" ? codePad.value.split("").join(" ") : "• • • • • •"
                            textFormat: Text.PlainText
                            color: codePad.value !== "" ? Theme.text : Theme.textFaint
                            font.family: Theme.family
                            font.pixelSize: 40
                            font.features: { "tnum": 1 }
                        }
                        Text {
                            width: parent.width
                            visible: root.stage === "review" || root.stage === "cancelled"
                            wrapMode: Text.WordWrap
                            text: root.change.message || ""
                            textFormat: Text.PlainText
                            color: Theme.alert
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        Text {
                            width: parent.width
                            visible: (root.stage === "review" || root.stage === "cancelled") && (root.change.failures || 0) > 0
                            wrapMode: Text.WordWrap
                            text: "Failed attempts " + (root.change.failures || 0) + " of " + (root.change.max_failures || 3)
                            textFormat: Text.PlainText
                            color: Theme.textDim
                            font.family: Theme.family
                            font.pixelSize: Theme.fsCaption
                        }
                        Text {
                            width: parent.width
                            visible: root.stage === "done"
                            wrapMode: Text.WordWrap
                            text: root.change.message || "Done"
                            textFormat: Text.PlainText
                            color: Theme.ok
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        Row {
                            spacing: 12
                            PillButton {
                                objectName: "codeSubmit"
                                visible: root.stage === "code"
                                primary: true
                                text: "Submit code"
                                enabled: root.codeReady
                                onClicked: root.submitCode()
                            }
                            PillButton {
                                objectName: "cancelBtn"
                                text: root.stage === "done" || root.stage === "cancelled" ? "Close" : "Cancel"
                                onClicked: root.cancelChange()
                            }
                        }
                    }
                }

                // Connected Google Workspace MCP connectors (managed per-app in Apps)
                Column {
                    objectName: "googleRow"
                    visible: !root.isNew && !root.gating && root.google !== null
                    width: parent.width
                    spacing: 10
                    function connectedAppsCount() {
                        var svcs = (root.google && root.google.services) || ({})
                        var n = 0
                        for (var k in svcs) {
                            if (svcs[k] && svcs[k].granted && svcs[k].enabled)
                                n++
                        }
                        return n
                    }
                    Text {
                        objectName: "googleStatus"
                        width: parent.width
                        wrapMode: Text.WordWrap
                        text: {
                            if (!root.google) return ""
                            if (root.google.busy) return "Finish authorizing the app in the browser"
                            var cnt = parent.connectedAppsCount()
                            if (cnt > 0)
                                return "Google MCP apps (" + cnt + " active)"
                                       + (root.google.email ? " · " + root.google.email : "")
                            if (root.google.connected)
                                return "Signed in (" + (root.google.email || "Google") + ") · no apps enabled"
                            return "No Google MCP apps connected · authorize per-app in Apps"
                        }
                        textFormat: Text.PlainText
                        color: parent.connectedAppsCount() > 0 ? Theme.ok : Theme.textDim
                        font.family: Theme.family
                        font.pixelSize: Theme.fsBody
                    }
                    Text {
                        objectName: "googleError"
                        width: parent.width
                        wrapMode: Text.WordWrap
                        visible: !!root.google && !!root.google.error
                        text: root.google && root.google.error ? root.google.error : ""
                        textFormat: Text.PlainText
                        color: Theme.alert
                        font.family: Theme.family
                        font.pixelSize: Theme.fsCaption
                    }
                    Row {
                        spacing: 12
                        PillButton {
                            objectName: "googleManageApps"
                            visible: !!root.google && !root.google.busy && !root.confirmGoogleOff
                            text: "Manage Apps"
                            onClicked: assistant.actionTriggered("driver_tab", ({ "tab": "apps" }))
                        }
                        PillButton {
                            objectName: "googleCancel"
                            visible: !!root.google && root.google.busy === true
                            text: "Cancel"
                            onClicked: assistant.actionTriggered("driver_google_cancel", ({}))
                        }
                        PillButton {
                            objectName: "googleDisconnect"
                            visible: !!root.google && root.google.connected === true && !root.confirmGoogleOff
                            text: "Disconnect all"
                            onClicked: root.confirmGoogleOff = true
                        }
                        Text {
                            visible: root.confirmGoogleOff
                            anchors.verticalCenter: parent.verticalCenter
                            text: "Disconnect all Google apps?"
                            textFormat: Text.PlainText
                            color: Theme.text
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                        }
                        PillButton {
                            objectName: "googleDisconnectConfirm"
                            visible: root.confirmGoogleOff
                            text: "Disconnect"
                            onClicked: {
                                assistant.actionTriggered("driver_google_disconnect", ({ "id": root.selectedId }))
                                root.confirmGoogleOff = false
                            }
                        }
                        PillButton {
                            objectName: "googleDisconnectKeep"
                            visible: root.confirmGoogleOff
                            text: "Keep"
                            onClicked: root.confirmGoogleOff = false
                        }
                    }
                }

                // remove profile
                Row {
                    spacing: 12
                    visible: !root.isNew && !root.gating
                    PillButton {
                        visible: !root.confirmRemove
                        text: "Remove profile"
                        onClicked: root.confirmRemove = true
                    }
                    Text {
                        visible: root.confirmRemove
                        anchors.verticalCenter: parent.verticalCenter
                        text: "Remove " + (root.current ? root.current.name : "") + "?"
                        textFormat: Text.PlainText
                        color: Theme.text
                        font.family: Theme.family
                        font.pixelSize: Theme.fsBody
                    }
                    PillButton {
                        objectName: "removeConfirm"
                        visible: root.confirmRemove
                        text: "Remove"
                        onClicked: {
                            assistant.actionTriggered("driver_profile_remove", ({ "id": root.selectedId }))
                            root.confirmRemove = false
                        }
                    }
                    PillButton {
                        visible: root.confirmRemove
                        text: "Keep"
                        onClicked: root.confirmRemove = false
                    }
                }
            }

            Item {
                id: pads
                width: phonePad.implicitWidth
                height: phonePad.implicitHeight
                PhoneKeypad {
                    id: phonePad
                    objectName: "phonePad"
                    visible: root.stage === "idle" || root.stage === "review"
                    allowPlus: true
                    maxLength: 16
                }
                PhoneKeypad {
                    id: codePad
                    objectName: "codePad"
                    visible: root.stage === "code"
                    allowPlus: false
                    maxLength: 6
                }
            }
        }
    }
}
