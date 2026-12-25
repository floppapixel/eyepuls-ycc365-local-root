data=open("camd_ui.html","rb").read()
with open("ui_embed.h","w",encoding="ascii") as f:
    f.write("/* generated from camd_ui.html */\n")
    f.write("static const unsigned char ui_html[] = {\n")
    for i in range(0,len(data),20):
        f.write(",".join(str(b) for b in data[i:i+20])+",\n")
    f.write("};\n")
    f.write("static const unsigned int ui_html_len = %d;\n"%len(data))
print("html bytes",len(data))
