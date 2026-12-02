import QtQuick
import ".."

// Full research brief. Opened from the job card. Every string from the brief is plain text.
GlassPanel {
    id: root
    property var brief: ({})
    radius: Theme.radiusCard
    topTint: "#111b40"
    bottomTint: "#0a1230"
    borderColor: Theme.hairlineHi

    readonly property var sections: brief && brief.sections ? brief.sections : []
    readonly property var questions: brief && brief.questions_to_ask ? brief.questions_to_ask : []
    readonly property var sources: brief && brief.sources ? brief.sources : []
    readonly property var workspace: brief && brief.workspace ? brief.workspace : ({})
    readonly property var drive: workspace.drive ? workspace.drive : ({ "state": "idle" })
    readonly property var mail: workspace.email ? workspace.email : ({ "state": "idle" })
    readonly property string workspaceError: drive.error ? drive.error : (mail.error ? mail.error : "")
    readonly property string workspaceNote: drive.state === "saved" ? "Saved to Drive"
                                          : mail.state === "saved" ? "Email draft created" : ""

    MouseArea { anchors.fill: parent }

    component Marker: Item {
        id: mk
        property string status: "single_source"
        width: 14; height: 14
        Rectangle {
            visible: mk.status !== "conflicting"
            anchors.fill: parent
            radius: 7
            color: mk.status === "confirmed" ? Theme.ok : "transparent"
            border.width: mk.status === "confirmed" ? 0 : 2
            border.color: mk.status === "unverified" ? Theme.textFaint : Theme.textDim
        }
        Canvas {
            anchors.fill: parent
            visible: mk.status === "conflicting"
            onVisibleChanged: requestPaint()
            onPaint: {
                const ctx = getContext("2d")
                ctx.reset()
                ctx.fillStyle = Theme.action
                ctx.beginPath()
                ctx.moveTo(width / 2, 1)
                ctx.lineTo(width - 1, height - 1)
                ctx.lineTo(1, height - 1)
                ctx.closePath()
                ctx.fill()
            }
        }
    }

    function plainTexts() {
        const out = []
        function walk(it) {
            if (!it) return
            if (it.text) out.push(String(it.text))
            const kids = it.children || []
            for (let i = 0; i < kids.length; ++i) walk(kids[i])
        }
        walk(root)
        return out.join("\n")
    }
    function hostOf(url) {
        let h = String(url || "").replace(/^https?:\/\//, "").split("/")[0].split(":")[0]
        if (h.indexOf("www.") === 0) h = h.slice(4)
        return h
    }
    readonly property var commonWords: ["mini", "tamil", "nadu", "india", "small", "government", "scheme",
        "schemes", "subsidy", "tractor", "tractors", "price", "prices", "farmers", "state", "central", "loan",
        "loans", "official", "page", "source", "sources", "bank", "rates", "rate"]
    function brandWords() {
        const words = []
        for (let i = 0; i < sections.length; ++i) {
            const claims = sections[i].claims || []
            for (let j = 0; j < claims.length; ++j) {
                const found = String(claims[j].text || "").match(/\b[A-Z][a-z]{3,}\b/g) || []
                for (let k = 0; k < found.length; ++k) {
                    const w = found[k].toLowerCase()
                    if (w.length >= 4 && commonWords.indexOf(w) < 0) words.push(w)
                }
            }
        }
        return words
    }
    function tagFor(src) {
        const host = hostOf(src.url).toLowerCase()
        const tier = src.tier || ""
        if (tier === "official") return "GOV"
        if (tier === "low") return "LOW"
        const labels = host.split(/[.\-]/)
        const brands = brandWords()
        for (let i = 0; i < brands.length; ++i)
            if (labels.indexOf(brands[i]) >= 0) return "MAKER"
        return "WEB"
    }
    readonly property var tally: {
        const t = { confirmed: 0, single: 0, conflicting: 0, unverified: 0 }
        for (let i = 0; i < sections.length; ++i) {
            const claims = sections[i].claims || []
            for (let j = 0; j < claims.length; ++j) {
                const st = claims[j].status || "single_source"
                if (st === "confirmed") t.confirmed++
                else if (st === "conflicting") t.conflicting++
                else if (st === "unverified") t.unverified++
                else t.single++
            }
        }
        return t
    }
    function statusLabel(claim) {
        const st = claim.status || "single_source"
        const hosts = (claim.sources || []).map(s => hostOf(s.url)).filter(h => h !== "")
        const name = st === "confirmed" ? "Confirmed"
                   : st === "conflicting" ? "Disagree"
                   : st === "unverified" ? "Unverified" : "Single source"
        return hosts.length ? name + " · " + hosts.join(", ") : name
    }
    function conflicting(section) {
        return (section.claims || []).filter(c => c.status === "conflicting")
    }
    function ordinary(section) {
        return (section.claims || []).filter(c => c.status !== "conflicting")
    }

    Column {
        anchors.fill: parent
        anchors.margins: 28
        spacing: 16

        Row {
            id: header
            width: parent.width
            height: 64
            spacing: 16
            Text {
                id: titleText
                objectName: "briefTitle"
                text: root.brief && root.brief.title ? root.brief.title : "Brief"
                textFormat: Text.PlainText
                color: Theme.text
                font.family: Theme.familyDisplay
                font.pixelSize: 32
                font.weight: Font.Medium
                width: Math.min(implicitWidth, header.width * 0.5)
                elide: Text.ElideRight
                anchors.verticalCenter: parent.verticalCenter
            }
            Flow {
                id: chips
                width: Math.max(0, header.width - closeBtn.width - titleText.width - header.spacing * 2)
                anchors.verticalCenter: parent.verticalCenter
                spacing: 10
                Repeater {
                    model: [
                        { n: root.tally.confirmed, label: "confirmed", ink: Theme.ok },
                        { n: root.tally.single, label: "single source", ink: Theme.textDim },
                        { n: root.tally.conflicting, label: "disagree", ink: Theme.action },
                        { n: root.tally.unverified, label: "unverified", ink: Theme.textFaint }
                    ]
                    Rectangle {
                        visible: modelData.n > 0
                        height: 36; radius: 18
                        width: chipText.implicitWidth + 24
                        color: "transparent"
                        border.width: 1; border.color: modelData.ink
                        Text {
                            id: chipText
                            anchors.centerIn: parent
                            text: modelData.n + " " + modelData.label
                            textFormat: Text.PlainText
                            color: modelData.ink
                            font.family: Theme.family; font.pixelSize: 16
                        }
                    }
                }
            }
            Rectangle {
                id: closeBtn
                objectName: "briefClose"
                width: 64; height: 64; radius: 32
                anchors.verticalCenter: parent.verticalCenter
                color: Qt.rgba(0.55, 0.63, 1.0, 0.10)
                border.width: 1; border.color: Qt.rgba(0.66, 0.74, 1.0, 0.22)
                scale: closeMa.pressed ? 0.94 : 1.0
                Behavior on scale { NumberAnimation { duration: Theme.durFast; easing.type: Easing.OutQuad } }
                Icon { anchors.centerIn: parent; name: "close"; size: 30; color: Theme.iconInk }
                MouseArea {
                    id: closeMa
                    anchors.fill: parent
                    onClicked: assistant.triggerAction("brief_close")
                }
            }
        }

        Flickable {
            id: scroller
            width: parent.width
            height: parent.height - header.height - actions.height - workspaceStatus.height - 48
            contentWidth: width
            contentHeight: body.implicitHeight
            clip: true
            flickableDirection: Flickable.VerticalFlick

            Row {
                id: body
                width: scroller.width
                spacing: 24

                Flow {
                    id: topics
                    width: parent.width * 0.66
                    spacing: 16
                    Repeater {
                        model: root.sections
                        Rectangle {
                            width: (topics.width - topics.spacing) / 2
                            implicitHeight: secCol.implicitHeight + 28
                            radius: Theme.radiusInset
                            color: Theme.glassInset
                            border.width: 1
                            border.color: Theme.hairline
                            Column {
                                id: secCol
                                anchors.left: parent.left
                                anchors.right: parent.right
                                anchors.top: parent.top
                                anchors.margins: 14
                                spacing: 10
                                Text {
                                    width: parent.width
                                    text: modelData.heading || ""
                                    textFormat: Text.PlainText
                                    wrapMode: Text.Wrap
                                    color: Theme.text
                                    font.family: Theme.family
                                    font.pixelSize: 22
                                    font.weight: Font.Medium
                                }
                                Repeater {
                                    model: root.ordinary(modelData)
                                    Column {
                                        width: secCol.width
                                        spacing: 4
                                        Text {
                                            objectName: "briefClaim"
                                            width: parent.width
                                            text: modelData.text || ""
                                            textFormat: Text.PlainText
                                            wrapMode: Text.Wrap
                                            color: Theme.text
                                            font.family: Theme.family
                                            font.pixelSize: 18
                                        }
                                        Row {
                                            width: parent.width
                                            spacing: 8
                                            Marker {
                                                status: modelData.status || "single_source"
                                                anchors.verticalCenter: parent.verticalCenter
                                            }
                                            Text {
                                                width: parent.width - 22
                                                text: root.statusLabel(modelData)
                                                textFormat: Text.PlainText
                                                wrapMode: Text.Wrap
                                                color: modelData.status === "confirmed" ? Theme.ok
                                                     : modelData.status === "unverified" ? Theme.textFaint
                                                     : Theme.textDim
                                                font.family: Theme.family
                                                font.pixelSize: 15
                                            }
                                        }
                                    }
                                }
                                Rectangle {
                                    visible: root.conflicting(modelData).length > 0
                                    width: parent.width
                                    implicitHeight: disagreeCol.implicitHeight + 16
                                    radius: 12
                                    color: Qt.rgba(1.0, 0.70, 0.37, 0.10)
                                    border.width: 1
                                    border.color: Theme.action
                                    Column {
                                        id: disagreeCol
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.top: parent.top
                                        anchors.margins: 8
                                        spacing: 8
                                        Repeater {
                                            model: root.conflicting(modelData)
                                            Column {
                                                width: disagreeCol.width
                                                spacing: 4
                                                Text {
                                                    objectName: "briefClaim"
                                                    width: parent.width
                                                    text: modelData.text || ""
                                                    textFormat: Text.PlainText
                                                    wrapMode: Text.Wrap
                                                    color: Theme.text
                                                    font.family: Theme.family
                                                    font.pixelSize: 18
                                                }
                                                Row {
                                                    width: parent.width
                                                    spacing: 8
                                                    Marker {
                                                        status: "conflicting"
                                                        anchors.verticalCenter: parent.verticalCenter
                                                    }
                                                    Text {
                                                        width: parent.width - 22
                                                        text: root.statusLabel(modelData)
                                                        textFormat: Text.PlainText
                                                        wrapMode: Text.Wrap
                                                        color: Theme.action
                                                        font.family: Theme.family
                                                        font.pixelSize: 15
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                Column {
                    width: parent.width * 0.34 - 24
                    spacing: 18
                    Text {
                        width: parent.width
                        visible: !!(root.brief && root.brief.spoken)
                        text: root.brief && root.brief.spoken ? root.brief.spoken : ""
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        color: Theme.textDim
                        font.family: Theme.family
                        font.pixelSize: 18
                    }
                    Text {
                        objectName: "askDealer"
                        text: "Ask the dealer or office"
                        textFormat: Text.PlainText
                        color: Theme.text
                        font.family: Theme.family
                        font.pixelSize: 20
                        font.weight: Font.Medium
                    }
                    Repeater {
                        model: root.questions
                        Text {
                            width: parent.width
                            text: modelData
                            textFormat: Text.PlainText
                            wrapMode: Text.Wrap
                            color: Theme.textDim
                            font.family: Theme.family
                            font.pixelSize: 18
                        }
                    }
                    Flow {
                        width: parent.width
                        spacing: 8
                        Repeater {
                            model: root.sources
                            Rectangle {
                                height: 36
                                radius: 18
                                width: srcText.implicitWidth + 28
                                color: Qt.rgba(0.55, 0.63, 1.0, 0.08)
                                border.width: 1
                                border.color: Theme.hairline
                                Text {
                                    id: srcText
                                    anchors.centerIn: parent
                                    text: root.tagFor(modelData) + "  " + root.hostOf(modelData.url)
                                    textFormat: Text.PlainText
                                    color: Theme.textDim
                                    font.family: Theme.family
                                    font.pixelSize: 15
                                }
                            }
                        }
                    }
                }
            }
        }

        Text {
            id: workspaceStatus
            objectName: "workspaceStatus"
            width: parent.width
            height: text !== "" ? 28 : 0
            visible: text !== ""
            text: root.workspaceError !== "" ? root.workspaceError : root.workspaceNote
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: root.workspaceError !== "" ? Theme.alert : Theme.ok
            font.family: Theme.family
            font.pixelSize: Theme.fsCaption
        }

        Row {
            id: actions
            width: parent.width
            height: 64
            spacing: 18
            PillButton {
                text: "Ask a follow-up"
                icon: "mic"
                primary: true
                height: 64
                onClicked: assistant.triggerAction("follow_up")
            }
            PillButton {
                text: "Send to phone"
                icon: "phone"
                height: 64
                onClicked: assistant.triggerAction("send_to_phone")
            }
            PillButton {
                objectName: "driveBtn"
                text: root.drive.state === "saved" ? "Open in Drive"
                      : root.drive.state === "saving" ? "Saving…" : "Save to Drive"
                icon: "share"
                enabled: root.drive.state !== "saving"
                height: 64
                onClicked: assistant.triggerAction(root.drive.state === "saved" ? "brief_open_drive" : "brief_save_drive")
            }
            PillButton {
                objectName: "emailBtn"
                text: root.mail.state === "saved" ? "Draft created"
                      : root.mail.state === "saving" ? "Drafting…" : "Email me this"
                icon: "send"
                enabled: root.mail.state !== "saving" && root.mail.state !== "saved"
                height: 64
                onClicked: assistant.triggerAction("brief_email_me")
            }
        }
    }
}
