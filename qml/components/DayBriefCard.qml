import QtQuick
import ".."

// Day Brief. Sensitive rows show the fixed line and a lock, with no actions. A warning is one line.
// The card leaves 30 s after done. Draft rows time themselves and do not hold the card open.
Item {
    id: root
    property var brief: assistant ? assistant.dayBrief : ({})
    property bool dismissed: false
    property bool suppressed: false
    property string seenContent: ""
    readonly property int hideAfterMs: 30000
    readonly property int savedHoldMs: 5000
    readonly property int declinedHoldMs: 2000
    readonly property int missedHoldMs: 5000
    readonly property int proposeTimeoutMs: 30000
    readonly property int fadeMs: 400
    readonly property bool hideRunning: hideTimer.running
    readonly property string briefState: brief && brief.state ? String(brief.state) : ""
    readonly property bool open: briefState !== "" && !dismissed && !suppressed
    visible: open
    implicitHeight: open ? panel.height : 0
    clip: true

    onBriefChanged: sync()
    Component.onCompleted: sync()

    function contentKey(b) {
        var items = b && b.items ? b.items : []
        var drafts = b && b.drafts ? b.drafts : []
        var ids = []
        var i
        for (i = 0; i < items.length; i++)
            ids.push("i:" + items[i].id)
        for (i = 0; i < drafts.length; i++)
            ids.push("d:" + drafts[i].item_id)
        return ids.join(",")
    }

    function sync() {
        var b = root.brief || {}
        var state = b.state ? String(b.state) : ""
        if (state === "") {
            root.dismissed = false
            root.seenContent = ""
            hideTimer.stop()
            draftsModel.clear()
            return
        }
        var key = contentKey(b)
        var changed = key !== root.seenContent
        root.seenContent = key
        if (changed)
            root.dismissed = false
        if (state !== "done")
            hideTimer.stop()
        else if (changed)
            hideTimer.restart()
        else if (!root.dismissed && !hideTimer.running)
            hideTimer.start()
        syncDrafts()
    }

    function draftIndex(id) {
        var i
        for (i = 0; i < draftsModel.count; i++)
            if (draftsModel.get(i).itemId === id)
                return i
        return -1
    }

    function firstLine(text) {
        return shown(String(text || "").split("\n")[0])
    }

    function syncDrafts() {
        var drafts = root.brief && root.brief.drafts ? root.brief.drafts : []
        var seen = {}
        var i
        for (i = 0; i < drafts.length; i++) {
            var d = drafts[i]
            var id = String(d.item_id || "")
            if (!id || seen[id])
                continue
            seen[id] = true
            var state = String(d.state || "proposed")
            var idx = draftIndex(id)
            if (idx < 0) {
                draftsModel.append({
                    itemId: id,
                    to: shown(d.to),
                    subject: shown(d.subject),
                    line: firstLine(d.body),
                    phase: state === "saved" ? "saved" : state === "declined" ? "declined" : "ask"
                })
                continue
            }
            draftsModel.setProperty(idx, "to", shown(d.to))
            draftsModel.setProperty(idx, "subject", shown(d.subject))
            draftsModel.setProperty(idx, "line", firstLine(d.body))
            var phase = draftsModel.get(idx).phase
            if ((phase === "ask" || phase === "missed") && state === "saved")
                draftsModel.setProperty(idx, "phase", "saved")
            else if ((phase === "ask" || phase === "missed") && state === "declined")
                draftsModel.setProperty(idx, "phase", "declined")
        }
    }

    function markMissed(id) {
        var idx = draftIndex(id)
        if (idx >= 0 && draftsModel.get(idx).phase === "ask")
            draftsModel.setProperty(idx, "phase", "missed")
    }

    function dropDraft(id) {
        var idx = draftIndex(id)
        if (idx >= 0)
            draftsModel.remove(idx)
    }

    function shown(text) {
        return String(text || "").replace(/[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+/g, function (address) {
            var at = address.indexOf("@")
            var local = address.substring(0, at)
            var domain = address.substring(at)
            var i
            for (i = 0; i < local.length; i++) {
                var c = local.charAt(i)
                if ((c >= "a" && c <= "z") || (c >= "A" && c <= "Z") || (c >= "0" && c <= "9"))
                    return c + "…" + domain
            }
            return "…" + domain
        })
    }

    function act(itemId, action) {
        assistant.actionTriggered("day_brief_action", {"item_id": String(itemId), "action": String(action)})
    }

    function decide(itemId, decision) {
        assistant.actionTriggered("day_brief_draft", {"item_id": String(itemId), "decision": String(decision)})
    }

    function actionLabel(action) {
        if (action === "draft_reply")
            return "Draft reply"
        if (action === "navigate")
            return "Navigate"
        if (action === "remind")
            return "Remind"
        if (action === "dismiss")
            return "Dismiss"
        return ""
    }

    Timer {
        id: hideTimer
        interval: root.hideAfterMs
        onTriggered: root.dismissed = true
    }

    ListModel { id: draftsModel }

    Rectangle {
        id: panel
        objectName: "dayBriefCard"
        width: parent.width
        height: column.height + 36
        radius: 28
        color: Qt.rgba(0.07, 0.09, 0.16, 0.92)
        border.width: 1
        border.color: Theme.hairline

        Column {
            id: column
            x: 22
            y: 18
            width: parent.width - 44
            spacing: 12

            Text {
                objectName: "briefTitle"
                width: parent.width
                textFormat: Text.PlainText
                text: root.brief && root.brief.title ? root.brief.title : "Your day"
                color: Theme.text
                font.family: Theme.familyDisplay
                font.pixelSize: 32
                font.weight: Font.Medium
            }
            Text {
                objectName: "briefLoading"
                visible: root.briefState === "loading"
                width: parent.width
                textFormat: Text.PlainText
                text: "Getting your day ready"
                color: Theme.textDim
                font.family: Theme.family
                font.pixelSize: Theme.fsBody
            }

            Repeater {
                model: root.brief && root.brief.items ? root.brief.items : []
                delegate: Rectangle {
                    id: row
                    required property var modelData
                    required property int index
                    property string itemId: String(modelData.id || "")
                    property string kind: String(modelData.kind || "normal")
                    property var rowActions: (kind === "sensitive" || kind === "warning") ? [] : (modelData.actions || [])
                    objectName: "briefRow_" + itemId
                    width: column.width
                    height: Math.max(76, lineCol.implicitHeight + 20, actionsRow.implicitHeight + 12)
                    radius: 18
                    color: Qt.rgba(1, 1, 1, 0.04)

                    Rectangle {
                        id: tile
                        width: 48
                        height: 48
                        radius: 14
                        anchors.left: parent.left
                        anchors.leftMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        color: Qt.rgba(1, 1, 1, 0.06)
                        Icon {
                            anchors.centerIn: parent
                            name: modelData.source || "sparkle"
                            size: 26
                        }
                    }
                    Column {
                        id: lineCol
                        anchors.left: tile.right
                        anchors.leftMargin: 14
                        anchors.right: actionsRow.left
                        anchors.rightMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: 4
                        Row {
                            spacing: 8
                            Icon {
                                objectName: "briefLock_" + row.itemId
                                visible: row.kind === "sensitive"
                                name: "lock"
                                size: 22
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            Icon {
                                objectName: "briefShield_" + row.itemId
                                visible: row.kind === "warning"
                                name: "shield"
                                size: 22
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            Text {
                                visible: !!modelData.when
                                textFormat: Text.PlainText
                                text: modelData.when || ""
                                color: Theme.textFaint
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption
                                anchors.verticalCenter: parent.verticalCenter
                            }
                        }
                        Text {
                            objectName: "briefLine_" + row.itemId
                            width: lineCol.width
                            textFormat: Text.PlainText
                            text: root.shown(modelData.line)
                            color: Theme.text
                            font.family: Theme.family
                            font.pixelSize: Theme.fsBody
                            wrapMode: Text.WordWrap
                            maximumLineCount: 3
                            elide: Text.ElideRight
                        }
                    }
                    Row {
                        id: actionsRow
                        anchors.right: parent.right
                        anchors.rightMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: 8
                        Repeater {
                            model: row.rowActions
                            PillButton {
                                required property var modelData
                                objectName: "briefAction_" + row.itemId + "_" + modelData
                                visible: root.actionLabel(modelData) !== ""
                                text: root.actionLabel(modelData)
                                onClicked: root.act(row.itemId, modelData)
                            }
                        }
                    }
                }
            }

            Repeater {
                model: draftsModel
                delegate: Rectangle {
                    id: draft
                    required property string itemId
                    required property string phase
                    required property string to
                    required property string subject
                    required property string line
                    required property int index
                    objectName: "briefDraft_" + itemId
                    width: column.width
                    height: Math.max(76, draftCol.implicitHeight + 24)
                    radius: 18
                    color: Qt.rgba(1, 1, 1, 0.04)
                    opacity: 1

                    function arm() {
                        if (draft.phase === "ask") {
                            hold.stop()
                            fade.stop()
                            if (!askTimer.running)
                                askTimer.start()
                            return
                        }
                        askTimer.stop()
                        if (draft.phase !== "saved" && draft.phase !== "declined" && draft.phase !== "missed")
                            return
                        fade.stop()
                        draft.opacity = 1
                        hold.stop()
                        hold.interval = draft.phase === "declined" ? root.declinedHoldMs
                                      : draft.phase === "saved" ? root.savedHoldMs : root.missedHoldMs
                        hold.start()
                    }

                    Timer {
                        id: askTimer
                        interval: root.proposeTimeoutMs
                        onTriggered: root.markMissed(draft.itemId)
                    }
                    Timer {
                        id: hold
                        onTriggered: fade.start()
                    }
                    NumberAnimation {
                        id: fade
                        target: draft
                        property: "opacity"
                        to: 0
                        duration: root.fadeMs
                        onStopped: if (draft.opacity < 0.05) root.dropDraft(draft.itemId)
                    }
                    onPhaseChanged: arm()
                    Component.onCompleted: arm()

                    Column {
                        id: draftCol
                        x: 16
                        anchors.verticalCenter: parent.verticalCenter
                        width: parent.width - 32
                        spacing: 6
                        Column {
                            width: parent.width
                            spacing: 4
                            visible: draft.phase === "ask"
                            Text {
                                objectName: "draftTo_" + draft.itemId
                                width: parent.width
                                textFormat: Text.PlainText
                                text: draft.to
                                color: Theme.text
                                font.family: Theme.family
                                font.pixelSize: Theme.fsBody
                                elide: Text.ElideRight
                            }
                            Text {
                                objectName: "draftSubject_" + draft.itemId
                                width: parent.width
                                textFormat: Text.PlainText
                                text: draft.subject
                                color: Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption
                                elide: Text.ElideRight
                            }
                            Text {
                                objectName: "draftBody_" + draft.itemId
                                width: parent.width
                                textFormat: Text.PlainText
                                text: draft.line
                                color: Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsCaption
                                elide: Text.ElideRight
                            }
                        }
                        Row {
                            spacing: 8
                            visible: draft.phase === "ask"
                            PillButton {
                                objectName: "draftSave_" + draft.itemId
                                text: "Save"
                                primary: true
                                onClicked: root.decide(draft.itemId, "save")
                            }
                            PillButton {
                                objectName: "draftDiscard_" + draft.itemId
                                text: "Discard"
                                onClicked: root.decide(draft.itemId, "decline")
                            }
                        }
                        Row {
                            spacing: 10
                            visible: draft.phase !== "ask"
                            Icon {
                                objectName: "draftMail_" + draft.itemId
                                visible: draft.phase === "saved"
                                name: "gmail"
                                size: 22
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            Text {
                                objectName: "draftStatus_" + draft.itemId
                                textFormat: Text.PlainText
                                text: draft.phase === "saved"
                                      ? "Saved to Gmail Drafts — review and send it from Gmail"
                                      : draft.phase === "declined" ? "Draft discarded" : "Draft not saved"
                                color: draft.phase === "saved" ? Theme.ok : Theme.textDim
                                font.family: Theme.family
                                font.pixelSize: Theme.fsBody
                                anchors.verticalCenter: parent.verticalCenter
                            }
                        }
                    }
                }
            }
        }
    }
}
