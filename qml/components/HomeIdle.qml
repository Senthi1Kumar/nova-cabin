import QtQuick
import ".."

// Idle greeting. A live `home` map replaces the static suggestions; an empty map keeps them.
Column {
    id: root
    spacing: 26
    property var home: assistant ? assistant.home : ({})
    property string driverName: ""

    readonly property bool live: {
        var h = root.home
        if (!h)
            return false
        if (h.greeting)
            return true
        var chips = h.chips
        return !!(chips && chips.length)
    }
    readonly property var shownChips: {
        var h = root.home || {}
        var all = h.chips || []
        var out = []
        var i
        for (i = 0; i < all.length && out.length < 4; i++)
            out.push(all[i])
        return out
    }

    function fallbackGreeting() {
        var h = new Date().getHours()
        var part = h < 12 ? "morning" : (h < 18 ? "afternoon" : "evening")
        var name = root.driverName && root.driverName !== "Driver" ? ", " + root.driverName : ""
        return "Good " + part + name
    }

    function fallbackPrompt() {
        var p = assistant.providers || {}
        if (p.voice)
            return p.handsfree ? "Just start talking — or try one of these" : "Tap the orb to talk — or try one of these"
        return "Type a request — or try one of these"
    }

    function choose(id) {
        assistant.actionTriggered("home_chip", {"id": String(id)})
    }

    Text {
        objectName: "idleGreeting"
        width: root.width
        horizontalAlignment: Text.AlignRight
        textFormat: Text.PlainText
        text: root.live && root.home.greeting ? root.home.greeting : root.fallbackGreeting()
        color: Theme.text
        font.family: Theme.familyDisplay
        font.pixelSize: 44
        font.weight: Font.Light
        wrapMode: Text.WordWrap
    }
    Text {
        objectName: "idlePrompt"
        width: root.width
        horizontalAlignment: Text.AlignRight
        textFormat: Text.PlainText
        text: root.live && root.home.prompt ? root.home.prompt : root.fallbackPrompt()
        color: Theme.textDim
        font.family: Theme.family
        font.pixelSize: 24
        wrapMode: Text.WordWrap
    }
    Flow {
        visible: root.live
        width: root.width
        spacing: 14
        layoutDirection: Qt.RightToLeft
        Repeater {
            model: root.live ? root.shownChips : []
            PillButton {
                objectName: "homeChip_" + modelData.id
                text: modelData.label || ""
                icon: modelData.icon || "sparkle"
                onClicked: root.choose(modelData.id)
            }
        }
    }
    Flow {
        visible: !root.live
        width: root.width
        spacing: 14
        layoutDirection: Qt.RightToLeft
        Repeater {
            model: ["Plan a weekend trip to Lake Tahoe", "Find a coffee shop nearby",
                    "What's the weather tomorrow?", "Set the cabin to 70 and warm my seat",
                    "What's the latest tech news?"]
            PillButton {
                objectName: "idleChip_" + index
                text: modelData
                icon: "sparkle"
                onClicked: assistant.submitText(modelData)
            }
        }
    }
}
