// Shared by light.html and latch.html: adds up many noisy pictures, and then removes the last grain.
const DENOISE = `#version 300 es
precision highp float; uniform sampler2D a; out vec4 o; 
// The average so far.
vec3 G(ivec2 p){vec4 c=texelFetch(a,clamp(p,ivec2(0),textureSize(a,0)-1),0);return c.rgb/c.a;}
// Bright light keeps its orange colour instead of turning yellow.
vec3 curve(vec3 x){ return clamp((x*(2.51*x+.03))/(x*(2.43*x+.59)+.14),0.,1.); }
vec3 tm(vec3 x){ x=max(x,vec3(1e-6))*1.15; float m=max(x.r,max(x.g,x.b)); return mix(x/m*curve(vec3(m)),curve(x),.55); }
// Remove the last grain, without blurring edges.
void main(){ ivec2 p=ivec2(gl_FragCoord.xy); vec3 m=tm(G(p)); vec3 av=vec3(0); for(int y=-1;y<=1;y++)for(int x=-1;x<=1;x++)if(x!=0||y!=0)av+=tm(G(p+ivec2(x,y)))/8.; m=clamp(m,av*.75,av*1.25+.004); vec3 S=vec3(0); float W=0.; for(int y=-3;y<=3;y++)for(int x=-3;x<=3;x++){ vec3 c=tm(G(p+ivec2(x,y))); vec3 e=sqrt(c)-sqrt(m); float w=exp(-float(x*x+y*y)/6.-dot(e,e)*70.); S+=c*w; W+=w; } vec3 c=pow(S/W,vec3(1./2.2));
 // Limiting very bright rays takes away more red than green. Warm light must not turn green.
 if(c.r>c.b)c.g=min(c.g,c.r*.86);
 o=vec4(c,1); }`;
const T=document.getElementById.bind(document),cv=T('c'),gl=cv.getContext('webgl2',{preserveDrawingBuffer:true});
function prog(fs){const p=gl.createProgram();for(const [t,s] of [[gl.VERTEX_SHADER,'#version 300 es\nvoid main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);gl_Position=vec4(p*2.-1.,0,1);}'],[gl.FRAGMENT_SHADER,fs]]){const h=gl.createShader(t);gl.shaderSource(h,s);gl.compileShader(h);if(!gl.getShaderParameter(h,gl.COMPILE_STATUS))throw gl.getShaderInfoLog(h);gl.attachShader(p,h)}gl.linkProgram(p);return p}
// Renders one picture. `win` is the part of the wall you see: left, right, bottom, top.
function render(ang,base,W,H,win,samples){cv.width=W;cv.height=H;gl.getExtension('EXT_color_buffer_float');window.A??=prog(T('f').textContent.trim());window.B??=prog(DENOISE);
const tx=[0,1].map(()=>{const t=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,t);gl.texStorage2D(gl.TEXTURE_2D,1,gl.RGBA32F,W,H);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.NEAREST);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.NEAREST);const f=gl.createFramebuffer();gl.bindFramebuffer(gl.FRAMEBUFFER,f);gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,t,0);gl.clear(gl.COLOR_BUFFER_BIT);return{t,f}});
gl.viewport(0,0,W,H);const U=n=>gl.getUniformLocation(A,n);let i=0;gl.useProgram(A);gl.uniform1f(U('ang'),ang);gl.uniform1i(U('base'),base);gl.uniform2f(U('res'),W,H);gl.uniform4f(U('win'),...win);
while(i*4<samples){gl.bindTexture(gl.TEXTURE_2D,tx[i%2].t);gl.bindFramebuffer(gl.FRAMEBUFFER,tx[1-i%2].f);gl.uniform1i(U('n'),i);gl.drawArrays(gl.TRIANGLES,0,3);gl.finish();gl.readPixels(0,0,1,1,gl.RGBA,gl.FLOAT,new Float32Array(4));i++}
gl.useProgram(B);gl.bindTexture(gl.TEXTURE_2D,tx[i%2].t);gl.bindFramebuffer(gl.FRAMEBUFFER,null);gl.drawArrays(gl.TRIANGLES,0,3);const u=cv.toDataURL('image/webp',.9);tx.forEach(x=>{gl.deleteTexture(x.t);gl.deleteFramebuffer(x.f)});return u}
// Renders several angles under each other in one picture.
async function strip(angles, base, W, H, win, samples) {
  const all = document.createElement('canvas');
  all.width = W;
  all.height = H * angles.length;
  for (const [i, angle] of angles.entries()) {
    render(angle, base, W, H, win, samples);
    all.getContext('2d').drawImage(cv, 0, i * H);
  }
  return all.toDataURL('image/webp', 0.9);
}
