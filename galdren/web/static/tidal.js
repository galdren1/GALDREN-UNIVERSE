(() => {
  const section = document.querySelector("[data-tidal]");
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  if (!section) return;
  const toggle = section.querySelector(".tidal-motion-toggle");
  const reveal = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      reveal.unobserve(entry.target);
      if (!motion.matches) entry.target.classList.add("tidal-arrive");
    }
  }, {threshold:.12});
  document.querySelectorAll(".tidal-section-head, .tidal-index, .tidal-archive-empty, .tidal-about-inner, .tidal-contact .container, .review-grid").forEach(el => reveal.observe(el));

  if (navigator.connection?.saveData) return;
  const canvas = section.querySelector("canvas");
  const poster = section.querySelector("img");
  function initialize() {
    const gl = canvas.getContext("webgl", {alpha:true, antialias:false, powerPreference:"low-power"});
    if (!gl) return;
    function compile(type, source) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) return null;
      return shader;
    }
    const vert = compile(gl.VERTEX_SHADER, `
      attribute vec2 point;
      varying vec2 uv;
      void main(){ uv=point*.5+.5; gl_Position=vec4(point,0.,1.); }
    `);
    const frag = compile(gl.FRAGMENT_SHADER, `
      precision mediump float;
      varying vec2 uv;
      uniform sampler2D poster;
      uniform vec2 fit, pointer;
      uniform float time, travel;
      void main(){
        vec2 st=(uv-.5)*fit+.5;
        vec2 delta=(uv-pointer)*vec2(1.35,1.);
        float lens=exp(-dot(delta,delta)*6.);
        float wave=sin(st.x*11.+st.y*18.-time*1.35)+.4*sin(st.x*27.-st.y*20.+time*.85);
        float surface=smoothstep(.03,.29,st.y)*(1.-smoothstep(.68,.98,st.y));
        st+=vec2(.006,.011)*wave*surface*(.42+.58*lens);
        st+=(pointer-.5)*.052+vec2(0.,travel*.073);
        vec3 col=texture2D(poster,st).rgb;
        float reflection=sin(st.x*8.-st.y*11.+time*.74+pointer.x*1.4);
        float glint=pow(max(0.,reflection),7.);
        float metal=smoothstep(.14,.66,max(col.r,max(col.g,col.b)));
        col+=vec3(.13,.21,.25)*glint*metal*(.38+.62*lens);
        gl_FragColor=vec4(col,1.);
      }
    `);
    if (!vert || !frag) return;
    const program=gl.createProgram();
    gl.attachShader(program,vert); gl.attachShader(program,frag); gl.linkProgram(program);
    if (!gl.getProgramParameter(program,gl.LINK_STATUS)) return;
    gl.useProgram(program);
    gl.bindBuffer(gl.ARRAY_BUFFER,gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
    const point=gl.getAttribLocation(program,"point");
    gl.enableVertexAttribArray(point);
    gl.vertexAttribPointer(point,2,gl.FLOAT,false,0,0);
    gl.bindTexture(gl.TEXTURE_2D,gl.createTexture());
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);
    gl.texImage2D(gl.TEXTURE_2D,0,gl.RGB,gl.RGB,gl.UNSIGNED_BYTE,poster);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
    gl.uniform1i(gl.getUniformLocation(program,"poster"),0);
    const fit=gl.getUniformLocation(program,"fit");
    const cursor=gl.getUniformLocation(program,"pointer");
    const time=gl.getUniformLocation(program,"time");
    const travel=gl.getUniformLocation(program,"travel");
    let visible=false, raf=0, x=.5, y=.5, targetX=.5, targetY=.5, last=0;
    let sceneTime=0, scroll=0, paused=false, lost=false;
    function canDraw() {
      return visible && !document.hidden && !motion.matches && !paused && !lost;
    }
    function queue() {
      if (!raf && canDraw()) raf=requestAnimationFrame(draw);
    }
    function draw(ms) {
      raf=0;
      if (!canDraw()) return;
      if (ms-last<31) {queue();return;}
      sceneTime+=last ? Math.min((ms-last)/1000,.065) : 0;
      last=ms;
      const ratio=Math.min(1,1100/canvas.clientWidth,850/canvas.clientHeight);
      const w=Math.round(canvas.clientWidth*ratio), h=Math.round(canvas.clientHeight*ratio);
      if (!w || !h) return;
      if (canvas.width!==w || canvas.height!==h) {
        canvas.width=w; canvas.height=h; gl.viewport(0,0,w,h);
        const scale=(w/h)/(poster.naturalWidth/poster.naturalHeight);
        gl.uniform2f(fit,Math.min(1,scale)*.82,Math.min(1,1/scale)*.82);
      }
      x+=(targetX-x)*.075; y+=(targetY-y)*.075;
      const box=section.getBoundingClientRect();
      scroll+=(Math.min(1,Math.max(0,-box.top/box.height))-scroll)*.18;
      gl.uniform2f(cursor,x,y); gl.uniform1f(time,sceneTime);
      gl.uniform1f(travel,scroll);
      gl.drawArrays(gl.TRIANGLE_STRIP,0,4);
      section.classList.add("tidal-active");
      queue();
    }
    new IntersectionObserver(([entry])=>{visible=entry.isIntersecting;queue();}).observe(section);
    section.addEventListener("pointermove", e=>{
      if(e.pointerType!=="mouse") return;
      const b=section.getBoundingClientRect();
      targetX=(e.clientX-b.left)/b.width; targetY=1-(e.clientY-b.top)/b.height;
    },{passive:true});
    section.addEventListener("pointerleave",()=>{targetX=targetY=.5;});
    document.addEventListener("visibilitychange",queue);
    function updateControl() {
      toggle.hidden=motion.matches || lost;
      toggle.setAttribute("aria-pressed",String(paused));
      toggle.textContent=paused ? "Продолжить анимацию" : "Пауза анимации";
    }
    toggle.addEventListener("click",()=>{
      paused=!paused;
      updateControl();
      queue();
    });
    motion.addEventListener("change",()=>{
      if (motion.matches) section.classList.remove("tidal-active");
      updateControl();
      queue();
    });
    canvas.addEventListener("webglcontextlost",()=>{
      lost=true;
      section.classList.remove("tidal-active");
      updateControl();
    });
    updateControl();
  }
  poster.decode().then(initialize).catch(()=>{});
})();
